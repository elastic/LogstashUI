#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Atomic release-bundle storage, monotonic sequence allocation, and D-05 gate (SEC-01)."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
import os
import random
import re
import tarfile
import threading
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from django.conf import settings
from django.db import IntegrityError, OperationalError

from PipelineManager.decision_layer import bundle_compiler, conformance, pipeline_render
from PipelineManager.decision_layer.drain_engine import validate_non_empty_tokens
from PipelineManager.decision_layer.scrubber import (
    classify_literal_pii,
    verify_scrubbed_tree_conformance,
)
from PipelineManager.decision_layer import bundle_signer

logger = logging.getLogger(__name__)

_MAX_PUBLISH_ATTEMPTS = 64

REQUIRED_COMPILED_FILES = (
    "schema_profiles.json",
    "masks.json",
    "tree.json",
    "templates.json",
    "decisions.json",
)

_LOGSTASH_DIR = Path(__file__).resolve().parent / "logstash"
_SNAPSHOT_ROUTE_RB = _LOGSTASH_DIR / "snapshot_route.rb"
_ACTIONS_RB = _LOGSTASH_DIR / "actions.rb"
_DIGEST8_RE = re.compile(r"^[0-9a-f]{8}$")
_SAFE_ENGINE_ID_RE = re.compile(r"^[0-9a-f]{12}$")


class ReleasePublishError(ValueError):
    """Raised when a decision release fails pre-sign validation or publishing."""


def release_store_dir() -> Path:
    """Return the root directory where signed decision-release tarballs are stored."""
    configured = getattr(settings, "DECISION_RELEASES_DIR", None)
    if configured:
        root = Path(configured)
    else:
        data_dir = getattr(settings, "DATA_DIR", None)
        if data_dir:
            root = Path(data_dir) / "decision_releases"
        else:
            from LogstashUI.paths import resolve_data_dir

            root = resolve_data_dir() / "decision_releases"
    root.mkdir(parents=True, exist_ok=True)
    return root


def release_archive_filename(release_seq: int, digest8: str) -> str:
    if not isinstance(release_seq, int) or release_seq <= 0:
        raise ValueError(f"Invalid release_seq: {release_seq!r}")
    if not isinstance(digest8, str) or not _DIGEST8_RE.match(digest8):
        raise ValueError(f"Invalid digest8: {digest8!r}")
    return f"release_{release_seq}_{digest8}.tar.gz"


def release_archive_path(release_seq: int, digest8: str) -> Path:
    return release_store_dir() / release_archive_filename(release_seq, digest8)


def _coerce_bytes(value: bytes | bytearray | str) -> bytes:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8")
    raise TypeError(f"Expected bytes or str, got {type(value).__name__}")


def validate_compiled_bundle_second_scan(compiled_files: Mapping[str, bytes | str]) -> None:
    """Run D-05 PII, secret, empty-token, and tree-conformance checks before signing.

    Refuses to publish if any compiled template carries a literal PII/secret token,
    an empty token, or a tree/template mismatch.
    """
    for name in REQUIRED_COMPILED_FILES:
        if name not in compiled_files:
            raise ReleasePublishError(f"Missing required compiled bundle file: {name}")

    try:
        templates = json.loads(_coerce_bytes(compiled_files["templates.json"]).decode("utf-8"))
        tree = json.loads(_coerce_bytes(compiled_files["tree.json"]).decode("utf-8"))
        masks = json.loads(_coerce_bytes(compiled_files["masks.json"]).decode("utf-8"))
        profiles = json.loads(_coerce_bytes(compiled_files["schema_profiles.json"]).decode("utf-8"))
        decisions = json.loads(_coerce_bytes(compiled_files["decisions.json"]).decode("utf-8"))
    except Exception as exc:
        raise ReleasePublishError(f"Invalid JSON in compiled bundle: {exc}") from exc

    if not isinstance(templates, list):
        raise ReleasePublishError("templates.json must be a JSON list")
    if not isinstance(tree, dict):
        raise ReleasePublishError("tree.json must be a JSON object")
    if not isinstance(masks, dict) or "whitespace" not in masks or "rules" not in masks:
        raise ReleasePublishError("masks.json must define 'whitespace' and 'rules'")
    if not isinstance(profiles, dict) or not profiles:
        raise ReleasePublishError("schema_profiles.json must define at least one profile")
    if (
        not isinstance(decisions, dict)
        or not isinstance(decisions.get("flows"), dict)
        or not isinstance(decisions.get("bindings"), dict)
    ):
        raise ReleasePublishError("decisions.json must define 'flows' and 'bindings'")

    for idx, tpl in enumerate(templates):
        if not isinstance(tpl, dict):
            raise ReleasePublishError(f"templates.json[{idx}] must be an object")
        tkey = tpl.get("key") or tpl.get("id") or idx
        tokens = tpl.get("tokens")
        try:
            validate_non_empty_tokens(tokens)
        except Exception as exc:
            raise ReleasePublishError(
                f"D-05 second-scan refusal: template {tkey!r} failed token validation: {exc}"
            ) from exc

        for tok_idx, tok in enumerate(tokens):
            reason = classify_literal_pii(str(tok))
            if reason is not None:
                raise ReleasePublishError(
                    f"D-05 second-scan refusal: template {tkey!r} token[{tok_idx}] "
                    f"triggered literal PII/secret rule '{reason}'"
                )

    try:
        verify_scrubbed_tree_conformance(templates, tree)
    except Exception as exc:
        raise ReleasePublishError(
            f"D-05 second-scan refusal: tree/template conformance failed: {exc}"
        ) from exc


def _extract_sink_ids(decisions_bytes: bytes) -> list[str]:
    decisions = json.loads(decisions_bytes.decode("utf-8"))
    sinks: set[str] = set()
    for flow_spec in (decisions.get("flows") or {}).values():
        out = (flow_spec or {}).get("out") or {}
        if isinstance(out, dict):
            for sid in out.keys():
                sinks.add(str(sid))
    return sorted(sinks)


def _retry_db_write(fn, *, max_retries: int = 32):
    """Retry transient SQLite lock contention without weakening conditional-UPDATE monotonicity."""
    for attempt in range(max_retries):
        try:
            return fn()
        except OperationalError:
            if attempt == max_retries - 1:
                raise
            time.sleep(min(0.05, 0.002 * (attempt + 1)) + random.uniform(0.0, 0.005))


def _next_candidate_release_seq(state: Any) -> int:
    """Return the next unused release_seq WITHOUT publishing it as the served seq.

    ``DecisionReleaseState.current_release_seq`` is the *served* pointer and only moves
    once a release's archive and row both exist. The candidate is therefore derived from
    the higher of that pointer and the highest ``DecisionRelease`` row ever written, so a
    seq whose publish failed halfway is never served and a seq with a row is never reused.
    The ``DecisionRelease.release_seq`` UNIQUE constraint is the actual claim.
    """
    from django.db.models import Max
    from PipelineManager.models import DecisionRelease, DecisionReleaseState

    served = (
        DecisionReleaseState.objects.filter(pk=state.pk)
        .values_list("current_release_seq", flat=True)
        .first()
    ) or 0
    highest_row = DecisionRelease.objects.aggregate(m=Max("release_seq"))["m"] or 0
    return max(int(served), int(highest_row)) + 1


def _discard_orphan_archive(dest_path: Path, release_seq: int) -> None:
    """Best-effort removal of an archive no DecisionRelease row points at."""
    from PipelineManager.models import DecisionRelease

    try:
        if DecisionRelease.objects.filter(
            release_seq=release_seq, archive_filename=dest_path.name
        ).exists():
            return
        dest_path.unlink(missing_ok=True)
    except Exception:  # pragma: no cover - cleanup must never mask the original error
        logger.warning("could not remove orphan release archive %s", dest_path, exc_info=True)


def _write_archive_atomically(dest_path: Path, members: Mapping[str, bytes]) -> tuple[str, int]:
    """Write a deterministic .tar.gz through <dest>.part, fsync, and os.replace."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    # Unique per writer: two publishers may race to the same seq/digest filename.
    part_path = Path(f"{dest_path}.{os.getpid()}-{threading.get_ident()}-{random.getrandbits(32):08x}.part")
    try:
        with open(part_path, "wb") as raw_fh:
            with gzip.GzipFile(fileobj=raw_fh, mode="wb", mtime=0) as gz_fh:
                with tarfile.open(fileobj=gz_fh, mode="w") as tf:
                    for member_name in sorted(members.keys()):
                        payload = members[member_name]
                        info = tarfile.TarInfo(name=member_name)
                        info.size = len(payload)
                        info.mode = 0o644
                        info.mtime = 0
                        info.uid = 0
                        info.gid = 0
                        info.uname = ""
                        info.gname = ""
                        tf.addfile(info, io.BytesIO(payload))
            raw_fh.flush()
            os.fsync(raw_fh.fileno())

        os.replace(part_path, dest_path)
        try:
            dir_fd = os.open(dest_path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except BaseException:
        try:
            if part_path.exists():
                part_path.unlink()
        except OSError:
            pass
        raise

    digest = hashlib.sha256()
    size = 0
    with open(dest_path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def publish_compiled_release(
    compiled_files: Mapping[str, bytes | str],
    *,
    sink_ids: Sequence[str] | None = None,
    conformance_bytes: bytes | None = None,
    snapshot_route_bytes: bytes | None = None,
    actions_bytes: bytes | None = None,
    rollback_from_seq: int | None = None,
    notify: bool = False,
):
    """Validate, sequence, sign, and atomically store a compiled decision release."""
    from PipelineManager.models import DecisionRelease, DecisionReleaseState

    normalized: dict[str, bytes] = {
        name: _coerce_bytes(compiled_files[name])
        for name in REQUIRED_COMPILED_FILES
        if name in compiled_files
    }
    validate_compiled_bundle_second_scan(normalized)

    if conformance_bytes is None:
        raw_conf = compiled_files.get("conformance.json")
        if raw_conf is not None:
            conformance_bytes = _coerce_bytes(raw_conf)
        else:
            conformance_bytes = conformance.generate_conformance_json(normalized)
    else:
        conformance_bytes = _coerce_bytes(conformance_bytes)

    snap_bytes = _SNAPSHOT_ROUTE_RB.read_bytes() if snapshot_route_bytes is None else bytes(snapshot_route_bytes)
    act_bytes = _ACTIONS_RB.read_bytes() if actions_bytes is None else bytes(actions_bytes)
    engine_id = pipeline_render.compute_engine_id(snap_bytes, act_bytes)
    if not _SAFE_ENGINE_ID_RE.match(engine_id):
        raise ReleasePublishError(f"Invalid engine_id: {engine_id!r}")

    if sink_ids is None:
        resolved_sinks = _extract_sink_ids(normalized["decisions.json"])
    else:
        resolved_sinks = sorted({str(s) for s in sink_ids})

    payload_members: dict[str, bytes] = {
        **normalized,
        "conformance.json": conformance_bytes,
        "engine/snapshot_route.rb": snap_bytes,
        "engine/actions.rb": act_bytes,
    }
    file_hashes = {
        name: hashlib.sha256(data).hexdigest()
        for name, data in sorted(payload_members.items())
    }

    state = bundle_signer.get_or_create_signing_state()
    release_row = None
    release_seq = 0
    digest8 = ""
    for attempt in range(_MAX_PUBLISH_ATTEMPTS):
        release_seq = _next_candidate_release_seq(state)
        manifest = {
            "format": 1,
            "release_seq": release_seq,
            "engine_id": engine_id,
            "sink_ids": resolved_sinks,
            "files": file_hashes,
        }
        manifest_bytes = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
        manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
        digest8 = manifest_sha256[:8]
        sig_bytes = bundle_signer.sign_manifest_bytes(state.encrypted_private_key, manifest_bytes)

        archive_members = {
            **payload_members,
            "manifest.json": manifest_bytes,
            "manifest.sig": sig_bytes,
        }
        archive_name = release_archive_filename(release_seq, digest8)
        dest_path = release_store_dir() / archive_name
        archive_sha256, archive_size = _write_archive_atomically(dest_path, archive_members)

        try:
            # Only OperationalError (lock contention, nothing committed) is retried inside
            # _retry_db_write; a duplicate release_seq raises IntegrityError and is handled
            # here by re-deriving a fresh seq and re-signing, never by re-running the create.
            release_row = _retry_db_write(
                lambda: DecisionRelease.objects.create(
                    release_seq=release_seq,
                    digest8=digest8,
                    engine_id=engine_id,
                    sink_ids=resolved_sinks,
                    archive_filename=archive_name,
                    archive_sha256=archive_sha256,
                    archive_size_bytes=archive_size,
                    manifest_sha256=manifest_sha256,
                    rollback_from_seq=rollback_from_seq,
                )
            )
        except IntegrityError:
            _discard_orphan_archive(dest_path, release_seq)
            time.sleep(min(0.05, 0.002 * (attempt + 1)) + random.uniform(0.0, 0.003))
            continue
        except BaseException:
            _discard_orphan_archive(dest_path, release_seq)
            raise
        break
    if release_row is None:
        raise RuntimeError("Failed to claim monotonic release_seq after concurrent retries")

    # Publish: move the served pointer to this release only now that its archive and row
    # exist. Conditional on "lower than" so the pointer is strictly monotonic and a slow
    # older publish can never move it backwards.
    moved = _retry_db_write(
        lambda: DecisionReleaseState.objects.filter(
            pk=state.pk,
            current_release_seq__lt=release_seq,
        ).update(
            current_release_seq=release_seq,
            current_digest8=digest8,
            current_engine_id=engine_id,
            current_sink_ids=resolved_sinks,
        )
    )

    # A slower publish overtaken by a higher seq is stored but never served; poking agents toward
    # it would only make them fetch a seq their watermark refuses.
    if notify and moved:
        notify_agents_of_release(release_seq)

    return release_row


def publish_release(
    release_input: bundle_compiler.ReleaseInput,
    *,
    snapshot_route_bytes: bytes | None = None,
    actions_bytes: bytes | None = None,
    notify: bool = False,
):
    """Compile a ``ReleaseInput`` and publish a signed release archive."""
    compiled = bundle_compiler.compile_release(release_input)
    sink_ids = sorted(str(s) for s in release_input.sink_registry.all_sinks().keys())
    # Only include sink_ids referenced by compiled flows if explicit sink_registry
    # has extra unused sinks? Wait: snapshot_route checks manifest['sink_ids'] against
    # @pipeline_sinks! Only flows actually routed to sinks require those sinks in the pipeline.
    flow_sinks = _extract_sink_ids(compiled["decisions.json"])
    if not flow_sinks and sink_ids:
        used_sinks: list[str] = []
    else:
        used_sinks = flow_sinks
    return publish_compiled_release(
        compiled,
        sink_ids=used_sinks,
        snapshot_route_bytes=snapshot_route_bytes,
        actions_bytes=actions_bytes,
        notify=notify,
    )


def rollback_release(target_seq: int, *, notify: bool = False):
    """Re-sign a prior release's exact files with a new, strictly higher ``release_seq``."""
    from PipelineManager.models import DecisionRelease

    target = DecisionRelease.objects.filter(release_seq=int(target_seq)).first()
    if target is None:
        raise ReleasePublishError(f"Cannot rollback: release_seq={target_seq} not found")
    archive_path = release_store_dir() / target.archive_filename
    if not archive_path.is_file():
        raise ReleasePublishError(
            f"Cannot rollback: archive for release_seq={target_seq} missing on disk"
        )

    extracted: dict[str, bytes] = {}
    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            if member.name in ("manifest.json", "manifest.sig"):
                continue
            fh = tf.extractfile(member)
            if fh is not None:
                extracted[member.name] = fh.read()

    compiled_files = {name: extracted[name] for name in REQUIRED_COMPILED_FILES}
    return publish_compiled_release(
        compiled_files,
        sink_ids=list(target.sink_ids or []),
        conformance_bytes=extracted.get("conformance.json"),
        snapshot_route_bytes=extracted.get("engine/snapshot_route.rb"),
        actions_bytes=extracted.get("engine/actions.rb"),
        rollback_from_seq=target.release_seq,
        notify=notify,
    )


def notify_agents_of_release(release_seq: int) -> None:
    """Best-effort async poke to all active enrolled/embedded agent connections."""
    from PipelineManager.agent_client import poke_decision_release
    from PipelineManager.models import Connection

    conns = list(
        Connection.objects.select_related("policy").filter(
            connection_type=Connection.ConnectionType.AGENT,
            is_active=True,
        )
    )
    for conn in conns:
        poke_decision_release(conn, release_seq)
