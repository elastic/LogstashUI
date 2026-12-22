#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Synthetic conformance vector generator, parity verifier, and Logstash 9.5.2 benchmark runner (FPR-02, SEC-03)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import statistics
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Mapping, Sequence

from PipelineManager.decision_layer import (
    ast_eval,
    bundle_compiler,
    contracts,
    pipeline_render,
)

_LOGSTASH_DIR = Path(__file__).resolve().parent / "logstash"
_SNAPSHOT_ROUTE_RB = _LOGSTASH_DIR / "snapshot_route.rb"
_ACTIONS_RB = _LOGSTASH_DIR / "actions.rb"
LOGSTASH_IMAGE = "docker.elastic.co/logstash/logstash:9.5.2"

_MASK_TOKEN_VALUES = {
    "<*>": "dl_synth_tok",
    "<NUM>": "4242",
    "<IP>": "192.0.2.77",
    "<HEX>": "deadbeefcafebabe",
    "<UUID>": "00000000-0000-4000-8000-000000000007",
}
_WILDCARD_TOKENS = frozenset(_MASK_TOKEN_VALUES.keys())


def default_corpus_dir() -> Path:
    env = os.environ.get("DECISION_LAYER_CORPUS") or os.environ.get("DECISION_LAYER_CORPUS_DIR")
    if env:
        base = Path(env)
        if (base / "spike-002-release").is_dir():
            return base / "spike-002-release"
        return base
    return Path.home() / ".local" / "share" / "logstashui-decision-layer" / "spike-002-release"


def verify_corpus_sha256(corpus_dir: Path) -> None:
    """Verify SHA256SUMS in corpus_dir; raises on missing corpus or mismatch (never skips)."""
    sums_path = corpus_dir / "SHA256SUMS"
    if not sums_path.is_file():
        raise FileNotFoundError(f"Missing corpus SHA256SUMS at {sums_path}")
    entries: list[tuple[str, str]] = []
    for raw_line in sums_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            raise ValueError(f"Malformed SHA256SUMS line: {raw_line!r}")
        expected_hex = parts[0].lower()
        rel_name = parts[-1].lstrip("*")
        entries.append((expected_hex, rel_name))
    if not entries:
        raise ValueError(f"SHA256SUMS at {sums_path} is empty")
    for expected_hex, rel_name in entries:
        target = corpus_dir / rel_name
        if not target.is_file():
            raise FileNotFoundError(f"Missing corpus file {target}")
        h = hashlib.sha256()
        with target.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        actual_hex = h.hexdigest().lower()
        if actual_hex != expected_hex:
            raise AssertionError(
                f"SHA256 mismatch for {target}: expected {expected_hex}, got {actual_hex}"
            )


def detect_container_runtime() -> str:
    env_rt = os.environ.get("DECISION_LAYER_CONTAINER_RUNTIME")
    candidates = [env_rt] if env_rt else ["podman", "docker"]
    for rt in candidates:
        if not rt:
            continue
        exe = shutil.which(rt)
        if not exe:
            continue
        try:
            proc = subprocess.run([exe, "info"], capture_output=True, text=True, timeout=10)
            if proc.returncode == 0:
                return exe
        except Exception:
            continue
    raise RuntimeError("No reachable container runtime found (podman or docker)")


def _coerce_compiled(
    compiled_or_files: bundle_compiler.CompiledRelease | Mapping[str, bytes],
) -> bundle_compiler.CompiledRelease:
    if isinstance(compiled_or_files, bundle_compiler.CompiledRelease):
        return compiled_or_files
    return bundle_compiler.CompiledRelease.from_files(compiled_or_files)


def _synthesize_from_template(tokens: Sequence[str], salt: int) -> str | None:
    """Instantiate a scrubbed template only if it contains at least one wildcard/mask token.

    Never emits un-templated static strings from the source corpus (D-05).
    """
    has_wild = any(tok in _WILDCARD_TOKENS or "<*>" in tok or "<NUM>" in tok or "<IP>" in tok for tok in tokens)
    if not has_wild:
        return None
    out: list[str] = []
    for idx, tok in enumerate(tokens):
        if tok in _MASK_TOKEN_VALUES:
            base = _MASK_TOKEN_VALUES[tok]
            if tok == "<*>":
                out.append(f"{base}_{salt}_{idx}")
            elif tok == "<NUM>":
                out.append(str(4200 + ((salt + idx) % 500)))
            else:
                out.append(base)
        else:
            replaced = tok
            replaced = replaced.replace("<*>", f"dl_synth_{salt}_{idx}")
            replaced = replaced.replace("<NUM>", str(4200 + ((salt + idx) % 500)))
            replaced = replaced.replace("<IP>", "192.0.2.77")
            replaced = replaced.replace("<HEX>", "deadbeefcafebabe")
            replaced = replaced.replace("<UUID>", "00000000-0000-4000-8000-000000000007")
            out.append(replaced)
    return " ".join(out)


def _ast_probe_values(op: str, node: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Synthesize matching, non-matching, and type-mismatched attribute dicts for an AST leaf."""
    if op in ("all", "any"):
        out = []
        for child in node.get("args", node.get("rules", ())):
            if isinstance(child, Mapping):
                out.extend(_ast_probe_values(str(child.get("op", "")), child))
        return out
    if op == "not":
        child = node.get("arg", node.get("rule"))
        if isinstance(child, Mapping):
            return _ast_probe_values(str(child.get("op", "")), child)
        return []

    field = str(node.get("field", ""))
    if not field:
        return []

    def _set_dotted(target: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
        parts = path.split(".")
        cur = target
        for part in parts[:-1]:
            nxt = cur.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                cur[part] = nxt
            cur = nxt
        cur[parts[-1]] = value
        return target

    samples: list[Any] = []
    if op in ("eq", "neq"):
        val = node.get("value")
        samples.extend([val, "__dl_other__", 999999 if not isinstance(val, int) else "999999", True])
    elif op == "in":
        vals = node.get("values", node.get("value", []))
        first = vals[0] if isinstance(vals, list) and vals else "x"
        samples.extend([first, "__dl_absent__", True if not isinstance(first, bool) else 1])
    elif op in ("gt", "gte", "lt", "lte"):
        val = node.get("value", 10)
        num = float(val) if isinstance(val, (int, float)) else 10.0
        samples.extend([num - 1, num, num + 1, str(val), True])
    elif op in ("prefix", "suffix", "contains"):
        val = str(node.get("value", "probe"))
        samples.extend([f"{val}_synth", f"synth_{val}", f"a_{val}_b", "dl_nomatch", 12345])
    elif op == "exists":
        samples.extend(["dl_present", None])
    elif op == "byte_len":
        samples.extend(["x", "dl_synth_probe_len", "x" * 64, 12345])

    results: list[dict[str, Any]] = []
    for sample in samples:
        ev: dict[str, Any] = {}
        if sample is not None or op == "exists":
            _set_dotted(ev, field, sample)
        results.append(ev)
    results.append({})  # missing field probe
    return results


def _merge_dicts(base: dict[str, Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in extra.items():
        if isinstance(v, Mapping) and isinstance(out.get(k), dict):
            out[k] = _merge_dicts(out[k], v)
        else:
            out[k] = v
    return out


def _compute_expected(compiled: bundle_compiler.CompiledRelease, ev: Mapping[str, Any]) -> dict[str, Any]:
    fp = bundle_compiler.compute_fingerprint(dict(ev), profiles=compiled.schema_profiles)
    if fp.body_kind == "text" and fp.body_text is not None:
        masked = bundle_compiler._apply_masks(fp.body_text, compiled._ws_re, compiled._mask_rules)
        matched = compiled._matcher.match(masked) if masked else None
        if matched is None:
            tkey = "t_pending"
            ver = 1
        else:
            tkey = str(matched)
            ver = compiled._template_versions[tkey]
        fp_key = bundle_compiler.format_fingerprint_key(
            fp.source_identity, fp.fieldset_hash, tkey, ver
        )
    else:
        tkey = fp.template_key
        ver = fp.template_version
        fp_key = fp.fingerprint_key
    row = compiled.evaluate(dict(ev))
    return {
        "source_identity": fp.source_identity,
        "fieldset_hash": fp.fieldset_hash,
        "template_key": tkey,
        "template_version": ver,
        "fingerprint_key": fp_key,
        "flow": row["flow"],
        # The whole row, so a JRuby divergence in any action field fails activation (finding I5).
        "out": row.get("out", {}),
        "drop": row.get("drop", False),
        "shadow": row.get("shadow", False),
        "sample_permille": row.get("sample_permille", 1000),
        "redact": row.get("redact", []),
    }


# Fixed operator library for the in-JRuby activation check (review finding I5). Every operator is
# probed with a match, a non-match, a type mismatch and a missing field, and with not/all/any over
# unknown children, because the release's own vectors may contain no conditions at all.
_AST_LIBRARY_NODES: tuple[dict[str, Any], ...] = (
    {"op": "eq", "field": "attributes.code", "value": 503},
    {"op": "neq", "field": "attributes.code", "value": 500},
    {"op": "in", "field": "attributes.env", "values": ["prod", "stage"]},
    {"op": "gt", "field": "attributes.code", "value": 499},
    {"op": "gte", "field": "attributes.code", "value": 503},
    {"op": "lt", "field": "attributes.code", "value": 504},
    {"op": "lte", "field": "attributes.code", "value": 502},
    {"op": "prefix", "field": "attributes.env", "value": "pr"},
    {"op": "suffix", "field": "attributes.env", "value": "od"},
    {"op": "contains", "field": "attributes.env", "value": "ro"},
    {"op": "exists", "field": "attributes.env"},
    {"op": "byte_len", "field": "attributes.env", "min": 2, "max": 4},
    {"op": "eq", "field": "attributes.user.email", "value": "dl@synth.invalid"},
    {"op": "not", "arg": {"op": "eq", "field": "attributes.code", "value": 503}},
    {"op": "not", "arg": {"op": "gte", "field": "attributes.code", "value": 500}},
    {"op": "all", "args": [{"op": "gte", "field": "attributes.code", "value": 500},
                           {"op": "eq", "field": "attributes.env", "value": "prod"}]},
    {"op": "any", "args": [{"op": "lt", "field": "attributes.code", "value": 400},
                           {"op": "prefix", "field": "attributes.env", "value": "st"}]},
    {"op": "not", "arg": {"op": "all", "args": [{"op": "eq", "field": "attributes.code", "value": 1},
                                                {"op": "exists", "field": "attributes.env"}]}},
)
_AST_LIBRARY_EVENTS: tuple[dict[str, Any], ...] = (
    {"attributes": {"code": 503, "env": "prod", "user.email": "dl@synth.invalid"}},
    {"attributes": {"code": 500, "env": "stage"}},
    {"attributes": {"code": 503.0, "env": "dev"}},
    {"attributes": {"code": "503", "env": 7}},
    {"attributes": {"code": True, "env": None}},
    {"attributes": {"user": {"email": "dl@synth.invalid"}}},
    {},
)


def _ast_vectors(compiled: bundle_compiler.CompiledRelease, limit: int = 400) -> list[dict[str, Any]]:
    """Condition vectors evaluated directly by the engine's eval_ast, from the library and the release."""
    pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for node in _AST_LIBRARY_NODES:
        for ev in _AST_LIBRARY_EVENTS:
            pairs.append((node, ev))
    bindings_map = compiled.decisions.get("bindings", {}) if isinstance(compiled.decisions, Mapping) else {}
    for _fp_key, rows in sorted(bindings_map.items()):
        for row in rows if isinstance(rows, list) else ():
            when = row.get("when") if isinstance(row, Mapping) else None
            if isinstance(when, Mapping):
                for ev in _ast_probe_values(str(when.get("op", "")), when):
                    pairs.append((dict(when), ev))
    out = []
    seen: set[str] = set()
    for node, ev in pairs:
        key = json.dumps([node, ev], sort_keys=True, default=str)
        if key in seen:
            continue
        seen.add(key)
        out.append({"kind": "ast", "node": node, "event": ev, "expected": ast_eval.eval_ast(node, ev)})
        if len(out) >= limit:
            break
    return out


def _resolve_vectors(compiled: bundle_compiler.CompiledRelease, limit: int = 200) -> list[dict[str, Any]]:
    """Binding-resolution vectors: ordered bindings + their flow rows + an event -> the winning row.

    These run the engine's precedence logic and compare the whole row, so a broken resolver or a
    divergent row field fails activation even when no shipped event reaches a bound fingerprint.
    """
    flows_all = compiled.decisions.get("flows", {}) if isinstance(compiled.decisions, Mapping) else {}
    holding = dict(bundle_compiler.HOLDING_ROW)
    cases: list[tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]] = []
    # Synthetic precedence cases that hold whatever the release contains.
    syn_flows = {
        "dl_syn_hi": dict(holding, flow="dl_syn_hi", drop=True),
        "dl_syn_fb": dict(holding, flow="dl_syn_fb", out={"dl_sink": "dl-idx"}, redact=["attributes.secret"]),
    }
    syn_bindings = [
        {"flow": "dl_syn_missing", "when": None},
        {"flow": "dl_syn_hi", "when": {"op": "gte", "field": "attributes.code", "value": 500}},
        {"flow": "dl_syn_fb", "when": None},
    ]
    only_conditional = [{"flow": "dl_syn_hi", "when": {"op": "eq", "field": "attributes.env", "value": "prod"}}]
    for ev in _AST_LIBRARY_EVENTS:
        cases.append((syn_bindings, syn_flows, ev))
        cases.append((only_conditional, syn_flows, ev))
    # The release's own bindings and the rows they name.
    bindings_map = compiled.decisions.get("bindings", {}) if isinstance(compiled.decisions, Mapping) else {}
    for _fp_key, rows in sorted(bindings_map.items()):
        if not isinstance(rows, list) or not any(isinstance(r, Mapping) and r.get("when") for r in rows):
            continue
        flows = {r["flow"]: flows_all[r["flow"]] for r in rows if isinstance(r, Mapping) and r.get("flow") in flows_all}
        probes: list[dict[str, Any]] = [{}]
        for r in rows:
            when = r.get("when") if isinstance(r, Mapping) else None
            if isinstance(when, Mapping):
                probes.extend(_ast_probe_values(str(when.get("op", "")), when))
        for ev in probes:
            cases.append((rows, flows, ev))
    out = []
    seen: set[str] = set()
    for bindings, flows, ev in cases:
        key = json.dumps([bindings, ev], sort_keys=True, default=str)
        if key in seen:
            continue
        seen.add(key)
        if len(out) >= limit:
            break
        row = ast_eval.resolve_winning_flow(bindings, flows, ev)
        out.append(
            {
                "kind": "resolve",
                "bindings": bindings,
                "flows": flows,
                "event": ev,
                "expected": row if row is not None else holding,
            }
        )
    return out


def build_conformance_vectors(
    compiled_or_files: bundle_compiler.CompiledRelease | Mapping[str, bytes],
    *,
    max_template_vectors: int = 180,
) -> dict[str, Any]:
    """Build synthetic-only conformance vectors covering masks, Unicode/WS, empty/null/structured, token-0 wildcards, and AST operators."""
    compiled = _coerce_compiled(compiled_or_files)
    events: list[dict[str, Any]] = []

    # 1. Scrubbed template vectors (prioritize token-0 wildcards, then spread across remaining wildcarded templates)
    raw_templates = list(compiled.templates)
    token0_wild = [
        t for t in raw_templates
        if t.get("tokens") and (t["tokens"][0] in _WILDCARD_TOKENS or str(t["tokens"][0]).startswith("<"))
    ]
    other_wild = [t for t in raw_templates if t not in token0_wild]
    ordered_templates = token0_wild[:60] + other_wild
    added_tpl = 0
    for idx, tpl in enumerate(ordered_templates):
        if added_tpl >= max_template_vectors:
            break
        synth = _synthesize_from_template(tpl.get("tokens", []), idx + 1)
        if synth is None:
            continue
        events.append(
            {
                "resource": {"attributes": {"service.name": "dl-synth-svc"}},
                "body": {"text": synth},
                "attributes": {"synth_idx": idx},
            }
        )
        added_tpl += 1

    # 2. Mask boundaries, Unicode NFC/NFD, and whitespace folding (all synthetic)
    boundary_msgs = [
        "dl_synth_ip 192.0.2.42:8080 and [2001:db8::1]:443 done",
        "dl_synth_hex deadbeefcafebabe uuid 00000000-0000-4000-8000-000000000007 ok",
        "dl_synth_num café123 123café status=404 retry=3",
        "dl_synth_nfd caf\u0065\u0301\u00a0item\u300042\t\n  end",
        "dl_synth_nfc caf\u00e9 item 42 end",
        "dl_synth_punct (192.0.2.99), [deadbeef1234]; count:77!",
    ]
    for msg in boundary_msgs:
        events.append(
            {
                "resource": {"attributes": {"service.name": "dl-synth-boundary"}},
                "body": {"text": msg},
                "attributes": {"probe": "mask_unicode"},
            }
        )

    # 3. Empty, null, and structured bodies across otel_native / ecs_beats / syslog + unknown_service fallback
    edge_events: list[dict[str, Any]] = [
        {"resource": {"attributes": {"service.name": "dl-empty"}}, "body": {"text": ""}},
        {"resource": {"attributes": {"service.name": "dl-ws"}}, "body": {"text": "  \t\u00a0\u3000  "}},
        {"resource": {"attributes": {"service.name": "dl-null"}}, "body": None},
        {"resource": {"attributes": {"service.name": "dl-nilmsg"}}, "message": None},
        {
            "resource": {"attributes": {"service.name": "unknown_service:java"}},
            "otel": {"scope": {"name": "io.dl.synth"}},
            "event": {"name": "checkout.failed"},
            "body": {"order_id": 101, "items": [{"sku": "SYNTH-1"}], "nested": {"ok": True}},
        },
        {
            "ecs": {"version": "8.11.0"},
            "service": {"name": "dl-ecs-synth"},
            "event": {"action": "synth_login", "dataset": "auth.audit"},
            "message": "dl_synth_ecs user 42 logged in from 192.0.2.10",
        },
        {
            "syslog": {"appname": "dl-sshd-synth", "facility": "auth", "severity": "info"},
            "message": "dl_synth_syslog session 99 opened for 192.0.2.11",
        },
    ]
    events.extend(edge_events)

    # 4. AST condition probes (including type mismatches) from release decisions
    ast_count = 0
    bindings_map = compiled.decisions.get("bindings", {}) if isinstance(compiled.decisions, Mapping) else {}
    for fp_key, rows in sorted(bindings_map.items()):
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            when = row.get("when")
            if not isinstance(when, Mapping):
                continue
            probes = _ast_probe_values(str(when.get("op", "")), when)
            parts = fp_key.split("|")
            svc = parts[0].replace("%7C", "|").replace("%25", "%") if parts else "dl-ast-synth"
            for p_ev in probes[:6]:
                ev = _merge_dicts(
                    {
                        "resource": {"attributes": {"service.name": svc}},
                        "body": {"text": f"dl_synth_ast_probe {ast_count}"},
                    },
                    p_ev,
                )
                events.append(ev)
                ast_count += 1
                if ast_count >= 120:
                    break
            if ast_count >= 120:
                break
        if ast_count >= 120:
            break

    # Also synthesize generic AST operator & type-mismatch probes regardless of release AST bindings
    for probe_attr in (
        {"http": {"status_code": 503}, "env": "prod", "msg": "err_timeout"},
        {"http": {"status_code": "503"}, "env": 123, "msg": 404},
        {"http": {"status_code": True}, "flag": False},
    ):
        events.append(
            {
                "resource": {"attributes": {"service.name": "dl-ast-mismatch"}},
                "body": {"text": "dl_synth_ast_type_probe 777"},
                "attributes": probe_attr,
            }
        )

    vectors = []
    for idx, ev in enumerate(events):
        vectors.append(
            {
                "id": f"v{idx}",
                "event": ev,
                "expected": _compute_expected(compiled, ev),
            }
        )
    for extra in (*_ast_vectors(compiled), *_resolve_vectors(compiled)):
        extra["id"] = f"v{len(vectors)}"
        vectors.append(extra)
    return {"format": 1, "vectors": vectors}


def generate_conformance_json(
    compiled_or_files: bundle_compiler.CompiledRelease | Mapping[str, bytes],
    *,
    max_template_vectors: int = 180,
) -> bytes:
    payload = build_conformance_vectors(
        compiled_or_files, max_template_vectors=max_template_vectors
    )
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _stage_engine(bundles_root: Path, engine_id: str, snapshot_rb: Path, actions_rb: Path) -> None:
    eng = bundles_root / "engine" / engine_id
    eng.mkdir(parents=True, exist_ok=True)
    shutil.copy2(snapshot_rb, eng / "snapshot_route.rb")
    shutil.copy2(actions_rb, eng / "actions.rb")
    os.chmod(bundles_root / "engine", 0o755)
    os.chmod(eng, 0o755)
    os.chmod(eng / "snapshot_route.rb", 0o644)
    os.chmod(eng / "actions.rb", 0o644)


def _write_release_dir(
    bundles_root: Path,
    seq: int,
    compiled_files: Mapping[str, bytes],
    engine_id: str,
    sink_ids: Sequence[str],
    conformance_bytes: bytes,
) -> str:
    payloads = dict(compiled_files)
    payloads["conformance.json"] = conformance_bytes
    file_hashes = {
        name: hashlib.sha256(data).hexdigest() for name, data in sorted(payloads.items())
    }
    manifest = {
        "schema_version": 1,
        "release_seq": seq,
        "engine_id": engine_id,
        "sink_ids": sorted(sink_ids),
        "files": file_hashes,
    }
    manifest_bytes = json.dumps(manifest, sort_keys=True).encode("utf-8")
    digest8 = hashlib.sha256(manifest_bytes).hexdigest()[:8]
    rel_name = f"release_{seq}_{digest8}"
    rel_dir = bundles_root / rel_name
    rel_dir.mkdir(parents=True, exist_ok=True)
    for name, data in payloads.items():
        (rel_dir / name).write_bytes(data)
    (rel_dir / "manifest.json").write_bytes(manifest_bytes)
    return rel_name


def _swap_current(bundles_root: Path, rel_name: str) -> None:
    tmp_link = bundles_root / f"current.tmp.{os.getpid()}.{time.time_ns()}"
    os.symlink(rel_name, tmp_link)
    os.replace(tmp_link, bundles_root / "current")


def run_parity_check(
    corpus_dir: Path | None = None,
    *,
    snapshot_rb: Path | None = None,
    actions_rb: Path | None = None,
) -> dict[str, Any]:
    """Run Python vs JRuby parity across 204,000 corpus lines + synthetic structured/AST vectors."""
    cdir = default_corpus_dir() if corpus_dir is None else corpus_dir
    verify_corpus_sha256(cdir)
    rt = detect_container_runtime()

    snap_path = _SNAPSHOT_ROUTE_RB if snapshot_rb is None else snapshot_rb
    act_path = _ACTIONS_RB if actions_rb is None else actions_rb
    engine_id = pipeline_render.compute_engine_id(snap_path.read_bytes(), act_path.read_bytes())

    templates = json.loads((cdir / "templates.json").read_text(encoding="utf-8"))
    tree = json.loads((cdir / "tree.json").read_text(encoding="utf-8"))
    masks = json.loads((cdir / "masks.json").read_text(encoding="utf-8"))

    registry = contracts.SinkRegistry(
        [
            contracts.SinkDefinition(id="es_main", kind="elasticsearch"),
            contracts.SinkDefinition(id="s3_std", kind="s3", provider="s3", vault=False),
        ]
    )
    flows = [
        contracts.FlowDefinition(flow="ops_high", precedence=10, out={"es_main": "logs-ops-high"}),
        contracts.FlowDefinition(flow="ops_low", precedence=20, out={"es_main": "logs-ops-low"}),
        contracts.FlowDefinition(flow="archive_flow", precedence=30, out={"s3_std": "std"}),
        contracts.FlowDefinition(flow="struct_flow", precedence=40, out={"es_main": "logs-struct"}),
    ]

    sample_corpus_ev = {
        "message": "x",
        "seq_idx": 0,
        "attributes": {"code": 500, "tag": "alpha_prod_end"},
        "log": {"file": {"path": "/data/events.ndjson"}},
    }
    fp_corpus = bundle_compiler.compute_fingerprint(sample_corpus_ev)

    # Bind corpus templates with a mix of AST operators so every AST operator & type mismatch runs in parity
    ast_conditions = [
        {"op": "all", "args": [{"op": "gte", "field": "attributes.code", "value": 500}, {"op": "prefix", "field": "attributes.tag", "value": "alpha"}]},
        {"op": "any", "args": [{"op": "eq", "field": "attributes.code", "value": 503}, {"op": "suffix", "field": "attributes.tag", "value": "_end"}]},
        {"op": "not", "arg": {"op": "lt", "field": "attributes.code", "value": 400}},
        {"op": "in", "field": "attributes.code", "values": [500, 502, 503]},
        {"op": "neq", "field": "attributes.code", "value": 200},
        {"op": "gt", "field": "attributes.code", "value": 499},
        {"op": "lte", "field": "attributes.code", "value": 503},
        {"op": "contains", "field": "attributes.tag", "value": "prod"},
        {"op": "exists", "field": "attributes.tag"},
        {"op": "byte_len", "field": "attributes.tag", "min": 5, "max": 20},
    ]

    bindings: list[bundle_compiler.BindingSpec] = []
    for i, t in enumerate(templates):
        tid = int(t["id"])
        fp_key = bundle_compiler.format_fingerprint_key(
            fp_corpus.source_identity, fp_corpus.fieldset_hash, f"t{tid}", 1
        )
        if i % 3 == 0:
            cond = ast_conditions[i % len(ast_conditions)]
            bindings.append(bundle_compiler.BindingSpec(fingerprint_key=fp_key, flow="ops_high", when=cond))
            bindings.append(bundle_compiler.BindingSpec(fingerprint_key=fp_key, flow="ops_low"))
        elif i % 3 == 1:
            bindings.append(bundle_compiler.BindingSpec(fingerprint_key=fp_key, flow="archive_flow"))
        # i % 3 == 2 left unbound -> holding

    # Also bind synthetic structured / empty / ECS / syslog templates with AST rules
    synth_structural_samples = [
        {
            "resource": {"attributes": {"service.name": "checkout"}},
            "otel": {"scope": {"name": "io.checkout"}},
            "event": {"name": "order.created"},
            "body": {"order_id": 1, "items": [{"sku": "A"}]},
            "attributes": {"amount": 250, "tier": "vip_gold"},
            "seq_idx": 0,
            "log": {"file": {"path": "/data/events.ndjson"}},
        },
        {
            "resource": {"attributes": {"service.name": "empty-svc"}},
            "body": {"text": ""},
            "attributes": {"reason": "heartbeat"},
            "seq_idx": 0,
            "log": {"file": {"path": "/data/events.ndjson"}},
        },
        {
            "ecs": {"version": "8.11.0"},
            "service": {"name": "auth-ecs"},
            "event": {"action": "login"},
            "message": "User 101 logged in",
            "attributes": {"code": 200},
            "seq_idx": 0,
            "log": {"file": {"path": "/data/events.ndjson"}},
        },
        {
            "syslog": {"appname": "sshd", "facility": "auth", "severity": "info"},
            "message": "Accepted publickey for user 7",
            "seq_idx": 0,
            "log": {"file": {"path": "/data/events.ndjson"}},
        },
    ]
    for s_ev in synth_structural_samples:
        sfp = bundle_compiler.compute_fingerprint(s_ev)
        if sfp.body_kind == "text":
            continue
        bindings.append(
            bundle_compiler.BindingSpec(
                fingerprint_key=sfp.fingerprint_key,
                flow="struct_flow",
                when={"op": "gte", "field": "attributes.amount", "value": 100}
                if "amount" in s_ev.get("attributes", {})
                else {"op": "exists", "field": "attributes.reason"},
            )
        )
        bindings.append(bundle_compiler.BindingSpec(fingerprint_key=sfp.fingerprint_key, flow="ops_low"))

    compiled_files = bundle_compiler.compile_release(
        bundle_compiler.ReleaseInput(
            flows=flows,
            bindings=bindings,
            sink_registry=registry,
            templates=templates,
            tree=tree,
            masks=masks,
            min_support=1,
        )
    )
    compiled = bundle_compiler.CompiledRelease.from_files(compiled_files)
    conformance_bytes = generate_conformance_json(compiled)

    raw_lines = (cdir / "ref.ndjson").read_text(encoding="utf-8").splitlines()
    assert len(raw_lines) == 204_000, f"Expected 204000 corpus lines, got {len(raw_lines)}"

    all_events: list[dict[str, Any]] = []
    for idx, raw_line in enumerate(raw_lines):
        obj = json.loads(raw_line)
        # Rotate attribute values & types across corpus so all AST branches + mismatches fire
        if idx % 5 == 0:
            attrs = {"code": 503, "tag": "alpha_prod_end"}
        elif idx % 5 == 1:
            attrs = {"code": 200, "tag": "beta"}
        elif idx % 5 == 2:
            attrs = {"code": "503", "tag": 12345}  # deliberate type mismatch!
        elif idx % 5 == 3:
            attrs = {"code": 500, "tag": "alpha_other"}
        else:
            attrs = {"code": True, "tag": None}
        all_events.append(
            {
                "message": obj["message"],
                "seq_idx": idx,
                "attributes": attrs,
            }
        )

    # Append synthetic structured OTel, empty, null, ECS, syslog, and AST-edge events
    synth_events = [
        {
            "resource": {"attributes": {"service.name": "checkout"}},
            "otel": {"scope": {"name": "io.checkout"}},
            "event": {"name": "order.created"},
            "body": {"order_id": 10 + i, "items": [{"sku": f"S{i}"}]},
            "attributes": {"amount": 250 if i % 2 == 0 else "250", "tier": "vip_gold"},
            "seq_idx": 204_000 + i,
        }
        for i in range(40)
    ] + [
        {
            "resource": {"attributes": {"service.name": "empty-svc"}},
            "body": {"text": "" if i % 2 == 0 else "   	\u00a0  "},
            "attributes": {"reason": "heartbeat"} if i % 2 == 0 else {},
            "seq_idx": 204_040 + i,
        }
        for i in range(20)
    ] + [
        {
            "resource": {"attributes": {"service.name": "null-svc"}},
            "body": None,
            "attributes": {"reason": "heartbeat"},
            "seq_idx": 204_060 + i,
        }
        for i in range(10)
    ]
    all_events.extend(synth_events)

    work = Path(tempfile.mkdtemp(prefix="dl_parity_"))
    os.chmod(work, 0o777)
    try:
        rel_dir = work / "rel"
        data_dir = work / "data"
        conf_dir = work / "conf"
        out_dir = work / "out"
        for d in (rel_dir, data_dir, conf_dir, out_dir):
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o777)
        (rel_dir / "status").mkdir()
        os.chmod(rel_dir / "status", 0o777)
        _stage_engine(rel_dir, engine_id, snap_path, act_path)

        rel_name = _write_release_dir(
            rel_dir, 1, compiled_files, engine_id, ["es_main", "s3_std"], conformance_bytes
        )
        _swap_current(rel_dir, rel_name)

        with (data_dir / "events.ndjson").open("w", encoding="utf-8") as fh:
            for ev in all_events:
                fh.write(json.dumps(ev, ensure_ascii=False) + "\n")

        conf_text = f"""
input {{
  file {{
    path => "/data/events.ndjson"
    mode => "read"
    sincedb_path => "/dev/null"
    codec => json {{ ecs_compatibility => "disabled" }}
    file_completed_action => "log"
    file_completed_log_path => "/tmp/done_parity.log"
    exit_after_read => true
  }}
}}
filter {{
  ruby {{
    id => "dl_route"
    path => "/rel/engine/{engine_id}/snapshot_route.rb"
    script_params => {{
      "release_dir" => "/rel"
      "pipeline_id" => "main"
      "engine_id" => "{engine_id}"
      "sinks" => "es_main,s3_std"
    }}
  }}
  ruby {{
    id => "expose_parity"
    code => '
      dl = event.get("[@metadata][decision_layer]") || {{}}
      d = event.get("[@metadata][d]") || {{}}
      out = {{
        "seq_idx" => event.get("seq_idx"),
        "source_identity" => dl["source_identity"],
        "fieldset_hash" => dl["fieldset_hash"],
        "template_key" => dl["template_key"],
        "fp" => event.get("[@metadata][fp]"),
        "flow" => d["flow"]
      }}
      event.set("parity", out)
    '
  }}
}}
output {{
  file {{
    path => "/out/parity.ndjson"
    codec => line {{ format => "%{{[parity]}}" }}
  }}
}}
"""
        # Write ruby line output as JSON directly for fast, clean parsing
        conf_text = conf_text.replace(
            'codec => line { format => "%{[parity]}" }',
            'codec => json_lines',
        ).replace(
            'event.set("parity", out)',
            'event.set("source_identity", dl["source_identity"]); event.set("fieldset_hash", dl["fieldset_hash"]); event.set("template_key", dl["template_key"]); event.set("fp", event.get("[@metadata][fp]")); event.set("flow", d["flow"])',
        )
        (conf_dir / "parity.conf").write_text(conf_text, encoding="utf-8")

        proc = subprocess.run(
            [
                rt,
                "run",
                "--rm",
                "--cpus",
                "4",
                "-e",
                "LS_JAVA_OPTS=-Xms2g -Xmx2g",
                "-e",
                "XPACK_MONITORING_ENABLED=false",
                "-v",
                f"{rel_dir}:/rel",
                "-v",
                f"{data_dir}:/data:ro",
                "-v",
                f"{conf_dir}:/conf:ro",
                "-v",
                f"{out_dir}:/out",
                LOGSTASH_IMAGE,
                "-f",
                "/conf/parity.conf",
                "--pipeline.workers",
                "4",
                "--pipeline.batch.size",
                "500",
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr

        jruby_by_idx: dict[int, dict[str, Any]] = {}
        for line in (out_dir / "parity.ndjson").read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            doc = json.loads(line)
            jruby_by_idx[int(doc["seq_idx"])] = doc

        assert len(jruby_by_idx) == len(all_events), (
            f"Expected {len(all_events)} parity outputs, got {len(jruby_by_idx)}"
        )

        mismatches = 0
        examples: list[dict[str, Any]] = []
        for idx, ev in enumerate(all_events):
            py_ev = dict(ev)
            py_ev["log"] = {"file": {"path": "/data/events.ndjson"}}
            exp = _compute_expected(compiled, py_ev)
            got = jruby_by_idx[idx]
            exp_fp_meta = None if exp["template_key"] == "t_pending" else exp["fingerprint_key"]
            ok = (
                got.get("source_identity") == exp["source_identity"]
                and got.get("fieldset_hash") == exp["fieldset_hash"]
                and got.get("template_key") == exp["template_key"]
                and got.get("fp") == exp_fp_meta
                and got.get("flow") == exp["flow"]
            )
            if not ok:
                mismatches += 1
                if len(examples) < 10:
                    examples.append({"seq_idx": idx, "expected": exp, "got": got})

        return {
            "total_events": len(all_events),
            "corpus_events": len(raw_lines),
            "synthetic_events": len(synth_events),
            "mismatches": mismatches,
            "mismatch_examples": examples,
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _poll_stats(port: int) -> dict[str, Any]:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/_node/stats/pipelines/main", timeout=5) as resp:
        return json.load(resp)["pipelines"]["main"]


def _run_bench_container(
    *,
    rt: str,
    name: str,
    port: int,
    data_dir: Path,
    conf_dir: Path,
    conf_file: str,
    total_events: int,
    workers: int,
    batch_size: int,
    rel_dir: Path | None = None,
    out_dir: Path | None = None,
    swap_releases: Sequence[str] = (),
    swap_every_s: float = 2.0,
    timeout: float = 600.0,
) -> dict[str, Any]:
    subprocess.run([rt, "rm", "-f", name], capture_output=True)
    cmd = [
        rt,
        "run",
        "-d",
        "--name",
        name,
        "--cpus",
        str(workers),
        "-p",
        f"{port}:9600",
        "-e",
        "LS_JAVA_OPTS=-Xms2g -Xmx2g",
        "-e",
        "XPACK_MONITORING_ENABLED=false",
        "-v",
        f"{data_dir}:/data:ro",
        "-v",
        f"{conf_dir}:/conf:ro",
    ]
    if rel_dir is not None:
        cmd.extend(["-v", f"{rel_dir}:/rel"])
    if out_dir is not None:
        cmd.extend(["-v", f"{out_dir}:/out"])
    cmd.extend(
        [
            LOGSTASH_IMAGE,
            "-f",
            f"/conf/{conf_file}",
            "--pipeline.workers",
            str(workers),
            "--pipeline.batch.size",
            str(batch_size),
        ]
    )
    subprocess.run(cmd, check=True, capture_output=True)

    samples: list[tuple[float, int]] = []
    swaps: list[dict[str, Any]] = []
    last_st: dict[str, Any] | None = None
    t0 = time.time()
    next_swap_at: float | None = None
    swap_idx = 0
    try:
        while time.time() - t0 < timeout:
            time.sleep(0.25)
            try:
                st = _poll_stats(port)
                last_st = st
            except Exception:
                ins = subprocess.run(
                    [rt, "inspect", "-f", "{{.State.Running}}", name],
                    capture_output=True,
                    text=True,
                )
                if samples and ins.stdout.strip() != "true":
                    break
                continue
            out = (st.get("events") or {}).get("out")
            if out is None:
                continue
            now = time.time()
            samples.append((now, int(out)))
            if swap_releases and next_swap_at is None and out >= int(0.08 * total_events):
                next_swap_at = now + 0.5
            if swap_releases and next_swap_at is not None and now >= next_swap_at and swap_idx < len(swap_releases):
                if out < int(0.92 * total_events):
                    rel_name = swap_releases[swap_idx]
                    r = subprocess.run(
                        [
                            rt,
                            "exec",
                            name,
                            "sh",
                            "-c",
                            f"ln -sfn {rel_name} /rel/current.tmp && mv -T /rel/current.tmp /rel/current && date +%s%3N",
                        ],
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    swaps.append({"seq": swap_idx + 2, "rel_name": rel_name, "t_ms": int(r.stdout.strip())})
                    swap_idx += 1
                    next_swap_at = now + swap_every_s
            if int(out) >= total_events:
                break
        try:
            final = _poll_stats(port)
        except Exception:
            assert last_st is not None, f"Failed to poll stats for {name}"
            final = last_st
    finally:
        logs = subprocess.run([rt, "logs", name], capture_output=True, text=True).stdout
        subprocess.run([rt, "rm", "-f", name], capture_output=True)

    lo, hi = int(0.1 * total_events), int(0.9 * total_events)
    reached = samples[-1][1] if samples else 0
    if reached < hi:
        raise RuntimeError(
            f"Benchmark container {name} reached only {reached}/{total_events} events: {logs[-1500:]}"
        )
    a = next(x for x in samples if x[1] >= lo)
    b = next(x for x in samples if x[1] >= hi)
    eps = (b[1] - a[1]) / max(b[0] - a[0], 1e-6)

    filters: dict[str, Any] = {}
    for f in final.get("plugins", {}).get("filters", []):
        ev = f.get("events", {})
        n = int(ev.get("in") or 0)
        dur_ms = float(ev.get("duration_in_millis") or 0)
        filters[str(f.get("id"))] = {
            "events_in": n,
            "duration_ms": dur_ms,
            "us_per_event": round(1000.0 * dur_ms / n, 3) if n else None,
        }
    return {
        "eps": round(eps, 1),
        "events_in": int((final.get("events") or {}).get("in") or 0),
        "events_out": int((final.get("events") or {}).get("out") or 0),
        "duration_ms": float((final.get("events") or {}).get("duration_in_millis") or 0),
        "filters": filters,
        "swaps": swaps,
        "seconds": round(samples[-1][0] - t0, 2),
    }


def run_benchmark(
    corpus_dir: Path | None = None,
    *,
    rows: int = 100_000,
    workers: int = 8,
    batch_size: int = 125,
    reps: int = 1,
) -> dict[str, Any]:
    """Run 100k-row 8-worker input-bound benchmark against no-filter and no-swap controls on Logstash 9.5.2."""
    cdir = default_corpus_dir() if corpus_dir is None else corpus_dir
    verify_corpus_sha256(cdir)
    rt = detect_container_runtime()
    engine_id = pipeline_render.compute_engine_id()

    bench_path = cdir / "bench.ndjson"
    with bench_path.open("rb") as fh:
        total_events = sum(1 for _ in fh)
    assert total_events >= 1_000_000, f"Unexpected bench.ndjson line count: {total_events}"

    templates = json.loads((cdir / "templates.json").read_text(encoding="utf-8"))
    tree = json.loads((cdir / "tree.json").read_text(encoding="utf-8"))
    masks = json.loads((cdir / "masks.json").read_text(encoding="utf-8"))

    registry = contracts.SinkRegistry(
        [contracts.SinkDefinition(id="es_main", kind="elasticsearch")]
    )
    flows = [
        contracts.FlowDefinition(flow=f"f{i}", precedence=(i + 1) * 10, out={"es_main": f"logs-f{i}"})
        for i in range(7)
    ]

    sample_ev = {
        "message": "x",
        "event": {"original": "x"},
        "log": {"file": {"path": "/data/bench.ndjson"}},
    }
    fp_base = bundle_compiler.compute_fingerprint(sample_ev)

    work = Path(tempfile.mkdtemp(prefix="dl_bench_"))
    os.chmod(work, 0o777)
    try:
        rel_dir = work / "rel"
        conf_dir = work / "conf"
        out_dir = work / "out"
        for d in (rel_dir, conf_dir, out_dir):
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o777)
        (rel_dir / "status").mkdir()
        os.chmod(rel_dir / "status", 0o777)
        _stage_engine(rel_dir, engine_id, _SNAPSHOT_ROUTE_RB, _ACTIONS_RB)

        # Build 6 releases padded to `rows` entries (even releases shift template ids by +100000 to detect any skew)
        rel_names: list[str] = []
        expected_by_seq: dict[int, dict[str, str]] = {}
        offset = 100_000
        for seq in range(1, 7):
            off = offset if (seq % 2 == 0) else 0
            shifted_tpls = [dict(t, id=int(t["id"]) + off) for t in templates]
            shifted_tree = {
                n: {
                    "ids": [int(i) + off for i in node["ids"]],
                    "children": {tok: [int(i) + off for i in ids] for tok, ids in node["children"].items()},
                }
                for n, node in tree.items()
            }
            bindings = []
            seq_map: dict[str, str] = {}
            for t in shifted_tpls:
                tid = int(t["id"])
                base_id = tid - off
                if (base_id + seq) % 13 == 0:
                    continue
                fname = f"f{(base_id + seq) % 7}"
                fpk = bundle_compiler.format_fingerprint_key(
                    fp_base.source_identity, fp_base.fieldset_hash, f"t{tid}", 1
                )
                bindings.append(bundle_compiler.BindingSpec(fingerprint_key=fpk, flow=fname))
                seq_map[f"t{tid}"] = fname
            compiled_files = bundle_compiler.compile_release(
                bundle_compiler.ReleaseInput(
                    flows=flows,
                    bindings=bindings,
                    sink_registry=registry,
                    templates=shifted_tpls,
                    tree=shifted_tree,
                    masks=masks,
                    min_support=1,
                )
            )
            # Pad decisions.json bindings map to exact `rows` entries cleanly
            dec_obj = json.loads(compiled_files["decisions.json"].decode("utf-8"))
            bindings_pad = dec_obj.setdefault("bindings", {})
            pad_row = [{"flow": "f0", "out": {"es_main": "logs-f0"}, "archive_payload_mode": "redacted", "redact": [], "sample_permille": 1000, "drop": False, "shadow": False, "when": None}]
            idx_pad = 0
            while len(bindings_pad) < rows:
                bindings_pad[f"pad|{idx_pad:016x}|t0@v1"] = pad_row
                idx_pad += 1
            compiled_files["decisions.json"] = json.dumps(dec_obj, sort_keys=True, separators=(",", ":")).encode("utf-8")

            # Small synthetic conformance vectors so swap completes quickly inside < 1 s
            c_bytes = generate_conformance_json(compiled_files, max_template_vectors=24)
            rname = _write_release_dir(
                rel_dir, seq, compiled_files, engine_id, ["es_main"], c_bytes
            )
            rel_names.append(rname)
            expected_by_seq[seq] = seq_map

        # Write expected map for skew verification probe inside swap arm
        (conf_dir / "expected_map.json").write_text(
            json.dumps(expected_by_seq), encoding="utf-8"
        )

        # Write configs
        (conf_dir / "no_filter.conf").write_text(
            """
input {
  file {
    path => "/data/bench.ndjson"
    mode => "read"
    sincedb_path => "/dev/null"
    codec => json
    file_completed_action => "log"
    file_completed_log_path => "/tmp/done.log"
  }
}
filter {}
output { null {} }
""",
            encoding="utf-8",
        )

        (conf_dir / "no_swap.conf").write_text(
            f"""
input {{
  file {{
    path => "/data/bench.ndjson"
    mode => "read"
    sincedb_path => "/dev/null"
    codec => json
    file_completed_action => "log"
    file_completed_log_path => "/tmp/done_ns.log"
  }}
}}
filter {{
  ruby {{
    id => "snapshot_route"
    path => "/rel/engine/{engine_id}/snapshot_route.rb"
    script_params => {{
      "release_dir" => "/rel"
      "pipeline_id" => "main"
      "engine_id" => "{engine_id}"
      "sinks" => "es_main"
      "poll_ms" => "100"
    }}
  }}
  if [@metadata][d][shadow] {{
    mutate {{ id => "shadow_tag" add_tag => ["would_apply"] }}
  }} else {{
    ruby {{
      id => "actions"
      path => "/rel/engine/{engine_id}/actions.rb"
      script_params => {{ "archive_sinks" => "" }}
    }}
  }}
}}
output {{ null {{}} }}
""",
            encoding="utf-8",
        )

        (conf_dir / "stage_profile.conf").write_text(
            f"""
input {{
  file {{
    path => "/data/bench.ndjson"
    mode => "read"
    sincedb_path => "/dev/null"
    codec => json
    file_completed_action => "log"
    file_completed_log_path => "/tmp/done_sp.log"
  }}
}}
filter {{
  ruby {{
    id => "snapshot_route"
    path => "/rel/engine/{engine_id}/snapshot_route.rb"
    script_params => {{
      "release_dir" => "/rel"
      "pipeline_id" => "main"
      "engine_id" => "{engine_id}"
      "sinks" => "es_main"
      "poll_ms" => "100"
      "profile_stages" => "true"
      "stage_out" => "/out/stages.json"
    }}
  }}
  if [@metadata][d][shadow] {{
    mutate {{ id => "shadow_tag" add_tag => ["would_apply"] }}
  }} else {{
    ruby {{
      id => "actions"
      path => "/rel/engine/{engine_id}/actions.rb"
      script_params => {{ "archive_sinks" => "" }}
    }}
  }}
}}
output {{ null {{}} }}
""",
            encoding="utf-8",
        )

        # Swap + stall + skew probe scripts
        (conf_dir / "probe_start.rb").write_text(
            "def register(p); end\ndef filter(e); e.set('[@metadata][t0]', java.lang.System.nanoTime); [e]; end\n",
            encoding="utf-8",
        )
        (conf_dir / "probe_end.rb").write_text(
            """
require 'json'
java_import 'java.util.concurrent.atomic.AtomicLong'
java_import 'java.util.concurrent.ConcurrentHashMap'

def register(params)
  @max = AtomicLong.new(0)
  @n = AtomicLong.new(0)
  @skew = AtomicLong.new(0)
  @first = ConcurrentHashMap.new
  @expected = JSON.parse(File.read(params['expected_map']))
  @out_path = params['out']
  @th = Thread.new do
    loop do
      sleep 0.5
      flush_probe
    end
  end
end

def flush_probe
  data = {
    't_ms' => java.lang.System.currentTimeMillis,
    'n' => @n.getAndSet(0),
    'max_us' => @max.getAndSet(0),
    'skew' => @skew.get,
    'first_seen' => Hash[@first.to_a]
  }
  File.open(@out_path, 'a') { |f| f.puts(data.to_json) }
rescue
end

def filter(event)
  now = java.lang.System.nanoTime
  t0 = event.get('[@metadata][t0]')
  if t0
    us = (now - t0) / 1000
    us = 0 if us < 0
    loop do
      cur = @max.get
      break if us <= cur || @max.compareAndSet(cur, us)
    end
    @n.incrementAndGet
  end
  seq = event.get('[@metadata][release_seq]')
  if seq
    @first.putIfAbsent(seq.to_s, java.lang.System.currentTimeMillis)
    dl = event.get('[@metadata][decision_layer]')
    d = event.get('[@metadata][d]')
    if dl && d
      tkey = dl['template_key']
      smap = @expected[seq.to_s]
      if smap && tkey != 't_pending'
        want_flow = smap[tkey] || 'holding'
        @skew.incrementAndGet if d['flow'] != want_flow
      end
    end
  end
  [event]
end
""",
            encoding="utf-8",
        )
        (conf_dir / "swap_stall.conf").write_text(
            f"""
input {{
  file {{
    path => "/data/bench.ndjson"
    mode => "read"
    sincedb_path => "/dev/null"
    codec => json
    file_completed_action => "log"
    file_completed_log_path => "/tmp/done_sw.log"
  }}
}}
filter {{
  ruby {{
    id => "probe_start"
    path => "/conf/probe_start.rb"
  }}
  ruby {{
    id => "snapshot_route"
    path => "/rel/engine/{engine_id}/snapshot_route.rb"
    script_params => {{
      "release_dir" => "/rel"
      "pipeline_id" => "main"
      "engine_id" => "{engine_id}"
      "sinks" => "es_main"
      "poll_ms" => "100"
    }}
  }}
  ruby {{
    id => "probe_end"
    path => "/conf/probe_end.rb"
    script_params => {{
      "expected_map" => "/conf/expected_map.json"
      "out" => "/out/probe.ndjson"
    }}
  }}
  if [@metadata][d][shadow] {{
    mutate {{ id => "shadow_tag" add_tag => ["would_apply"] }}
  }} else {{
    ruby {{
      id => "actions"
      path => "/rel/engine/{engine_id}/actions.rb"
      script_params => {{ "archive_sinks" => "" }}
    }}
  }}
}}
output {{ null {{}} }}
""",
            encoding="utf-8",
        )

        nf_runs: list[dict[str, Any]] = []
        ns_runs: list[dict[str, Any]] = []
        base_port = 19630
        for rep in range(reps):
            _swap_current(rel_dir, rel_names[0])
            nf = _run_bench_container(
                rt=rt,
                name=f"dl_bench_nf_{os.getpid()}_{rep}",
                port=base_port,
                data_dir=cdir,
                conf_dir=conf_dir,
                conf_file="no_filter.conf",
                total_events=total_events,
                workers=workers,
                batch_size=batch_size,
            )
            nf_runs.append(nf)

            _swap_current(rel_dir, rel_names[0])
            ns = _run_bench_container(
                rt=rt,
                name=f"dl_bench_ns_{os.getpid()}_{rep}",
                port=base_port,
                data_dir=cdir,
                conf_dir=conf_dir,
                conf_file="no_swap.conf",
                total_events=total_events,
                workers=workers,
                batch_size=batch_size,
                rel_dir=rel_dir,
            )
            ns_runs.append(ns)

        # Stage-profiled run (profile_stages => true)
        _swap_current(rel_dir, rel_names[0])
        sp = _run_bench_container(
            rt=rt,
            name=f"dl_bench_sp_{os.getpid()}",
            port=base_port,
            data_dir=cdir,
            conf_dir=conf_dir,
            conf_file="stage_profile.conf",
            total_events=total_events,
            workers=workers,
            batch_size=batch_size,
            rel_dir=rel_dir,
            out_dir=out_dir,
        )
        stage_raw = json.loads((out_dir / "stages.json").read_text(encoding="utf-8"))
        st_n = max(int(stage_raw["count"]), 1)
        stage_us = {
            "profile_us": round(stage_raw["profile_ns"] / 1000.0 / st_n, 3),
            "fieldset_us": round(stage_raw["fieldset_ns"] / 1000.0 / st_n, 3),
            "normalize_us": round(stage_raw.get("normalize_ns", 0) / 1000.0 / st_n, 3),
            "mask_match_us": round(stage_raw["mask_match_ns"] / 1000.0 / st_n, 3),
            "ast_us": round(stage_raw["ast_ns"] / 1000.0 / st_n, 3),
        }
        stage_us["total_stages_us"] = round(
            stage_us["profile_us"]
            + stage_us["fieldset_us"]
            + stage_us["normalize_us"]
            + stage_us["mask_match_us"]
            + stage_us["ast_us"],
            3,
        )
        stage_us["match_and_lookup_us"] = round(
            stage_us["mask_match_us"] + stage_us["ast_us"], 3
        )

        # Live-swap run
        _swap_current(rel_dir, rel_names[0])
        sw = _run_bench_container(
            rt=rt,
            name=f"dl_bench_sw_{os.getpid()}",
            port=base_port,
            data_dir=cdir,
            conf_dir=conf_dir,
            conf_file="swap_stall.conf",
            total_events=total_events,
            workers=workers,
            batch_size=batch_size,
            rel_dir=rel_dir,
            out_dir=out_dir,
            swap_releases=rel_names[1:],
            swap_every_s=1.0,
        )

        probe_lines = [
            json.loads(line)
            for line in (out_dir / "probe.ndjson").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        first_seen: dict[int, int] = {}
        skew_total = 0
        worst_stall_us = 0
        steady_max_us = 0
        swap_times = [s["t_ms"] for s in sw["swaps"]]
        for pl in probe_lines:
            skew_total = max(skew_total, int(pl.get("skew", 0)))
            for k, v in pl.get("first_seen", {}).items():
                ki = int(k)
                first_seen[ki] = min(int(v), first_seen.get(ki, int(v)))
            mx = int(pl.get("max_us", 0))
            if any(st <= pl["t_ms"] <= st + 2000 for st in swap_times):
                worst_stall_us = max(worst_stall_us, mx)
            else:
                steady_max_us = max(steady_max_us, mx)

        swap_lags_ms: dict[int, int | str] = {}
        max_lag_ms = 0
        for s in sw["swaps"]:
            seq_id = s["seq"]
            if seq_id in first_seen:
                lag = first_seen[seq_id] - s["t_ms"]
                swap_lags_ms[seq_id] = lag
                max_lag_ms = max(max_lag_ms, lag)
            else:
                swap_lags_ms[seq_id] = "skipped" if any(k > seq_id for k in first_seen) else "no_traffic"

        nf_eps = statistics.median(r["eps"] for r in nf_runs)
        ns_eps = statistics.median(r["eps"] for r in ns_runs)
        loss_pct = round(100.0 * (nf_eps - ns_eps) / nf_eps, 2)
        whole_filter_plugin_us = statistics.median(
            r["filters"]["snapshot_route"]["us_per_event"] for r in ns_runs
        )
        # Break-even pipeline cost: per-worker CPU budget B where whole_filter / (B + whole_filter) <= 0.10 => B >= 9 * whole_filter
        no_filter_per_event_us = round((workers * 1_000_000.0) / nf_eps, 3)
        breakeven_pipeline_cost_us = (
            0.0
            if loss_pct <= 10.0
            else round(max(0.0, 9.0 * whole_filter_plugin_us - no_filter_per_event_us), 2)
        )

        return {
            "rows": rows,
            "workers": workers,
            "batch_size": batch_size,
            "total_events": total_events,
            "no_filter_eps": nf_eps,
            "no_swap_eps": ns_eps,
            "swap_eps": sw["eps"],
            "throughput_loss_pct": loss_pct,
            "whole_filter_plugin_us": whole_filter_plugin_us,
            "stage_breakdown_us": stage_us,
            "no_filter_per_event_us": no_filter_per_event_us,
            "breakeven_pipeline_cost_us": breakeven_pipeline_cost_us,
            "swaps_executed": len(sw["swaps"]),
            "swap_lags_ms": swap_lags_ms,
            "max_swap_lag_ms": max_lag_ms,
            "worst_per_batch_swap_stall_us": worst_stall_us,
            "steady_max_batch_us": steady_max_us,
            "lost_events": total_events - sw["events_out"],
            "skew_events": skew_total,
            "runs": {"no_filter": nf_runs, "no_swap": ns_runs, "stage_profile": sp, "swap": sw},
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)
