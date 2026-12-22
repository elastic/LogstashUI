#!/usr/bin/env python3
#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Developer CLI: export a mixed OTel corpus from ES and replay it through decision_layer.

Raw exports are written as .jsonl.gz outside any git working tree (mode 0700).
Summaries and reports contain aggregate counts and service names only.
"""

from __future__ import annotations

import argparse
import configparser
import copy
import gzip
import hashlib
import heapq
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

import requests

_REPO_SRC = Path(__file__).resolve().parent.parent / "src" / "logstashui"
if str(_REPO_SRC) not in sys.path:
    sys.path.insert(0, str(_REPO_SRC))

from PipelineManager.decision_layer import (  # noqa: E402
    contracts,
    drain_engine,
    fingerprint,
    scrubber,
    widening,
)

_READ_ONLY_ES_SEGMENTS = ("/_search", "/_count", "/_pit")
_BODY_ROOTS = ("body", "message")


def _build_keep_paths() -> tuple[frozenset[str], frozenset[str]]:
    scalar_paths: set[str] = {"@timestamp"}
    list_paths: set[str] = set()
    for profile in contracts.DEFAULT_SCHEMA_PROFILES.values():
        for key in (
            "structural_fields",
            "service_name_paths",
            "scope_name_paths",
            "k8s_workload_paths",
            "executable_paths",
            "input_tag_paths",
        ):
            for p in profile.get(key, ()):
                scalar_paths.add(str(p))
                if "." in str(p):
                    head, tail = str(p).split(".", 1)
                    if tail.isdigit():
                        list_paths.add(head)
        for p in profile.get("detect_paths", ()):
            # Container marker like "resource.attributes" is preserved as a dict skeleton;
            # leaf detect paths like "ecs.version" or "syslog.severity" keep scalar values.
            if p != "resource.attributes":
                scalar_paths.add(str(p))
    return frozenset(scalar_paths), frozenset(list_paths)


_KEEP_SCALAR_PATHS, _KEEP_LIST_PATHS = _build_keep_paths()


def default_corpus_root() -> Path:
    env = os.environ.get("DECISION_LAYER_CORPUS")
    base = Path(env).expanduser() if env else (Path.home() / ".local" / "share" / "logstashui-decision-layer")
    return base


def ensure_corpus_dir_mode(directory: Path) -> Path:
    ensure_outside_git_worktree(directory)
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    return directory


def ensure_outside_git_worktree(path: Path) -> Path:
    """Refuse any output path located inside any git working tree."""
    abs_path = Path(os.path.abspath(os.path.expanduser(str(path))))
    check_candidates = [abs_path, *abs_path.parents]
    for candidate in check_candidates:
        if (candidate / ".git").exists():
            raise ValueError(f"Refusing path inside git working tree: {path}")

    existing_ancestor = next((p for p in check_candidates if p.exists()), None)
    if existing_ancestor is not None:
        try:
            proc = subprocess.run(
                ["git", "-C", str(existing_ancestor), "rev-parse", "--is-inside-work-tree"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode == 0 and proc.stdout.strip() == "true":
                raise ValueError(f"Refusing path inside git working tree: {path}")
        except FileNotFoundError:
            pass
    return abs_path


def load_deploy_conf(conf_path: Path, section: str = "cloud") -> tuple[str, str]:
    """Load ES URL and API key from --deploy-conf without ever printing the key."""
    resolved = Path(os.path.expanduser(str(conf_path)))
    cp = configparser.ConfigParser()
    if not cp.read(resolved) or section not in cp:
        raise ValueError(f"Missing [{section}] section in deploy conf")
    url = cp[section]["url"].replace(".kb.", ".es.").rstrip("/")
    key = cp[section]["key"].strip()
    if not url or not key:
        raise ValueError(f"Incomplete [{section}] credentials in deploy conf")
    return url, key


class ReadOnlyESClient:
    """Read-only Elasticsearch HTTP client (_search, _count, _pit only). Never exposes credentials."""

    def __init__(self, base_url: str, api_key: str, *, timeout: int = 120, max_retries: int = 5) -> None:
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self.timeout = timeout
        self.max_retries = max_retries
        self._local = __import__("threading").local()

    def __repr__(self) -> str:
        return f"ReadOnlyESClient(base_url={self.base_url!r})"

    def _session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update(
                {
                    "Authorization": f"ApiKey {self._api_key}",
                    "Content-Type": "application/json",
                }
            )
            self._local.session = sess
        return sess

    def call(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
        m = method.upper()
        if m not in ("GET", "POST"):
            raise ValueError(f"ReadOnlyESClient refuses HTTP method {m}")
        if not any(seg in path for seg in _READ_ONLY_ES_SEGMENTS):
            raise ValueError(f"ReadOnlyESClient refuses non-read-only path: {path}")

        url = f"{self.base_url}{path}"
        payload = json.dumps(body) if body is not None else None
        last_err: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                resp = self._session().request(m, url, data=payload, timeout=self.timeout)
                if resp.status_code in (429, 500, 502, 503, 504):
                    print(
                        f"[es] retryable HTTP {resp.status_code} on {path} (attempt {attempt + 1}/{self.max_retries})",
                        file=sys.stderr,
                        flush=True,
                    )
                    time.sleep(min(16.0, 1.0 * (2**attempt)))
                    continue
                if resp.status_code >= 400:
                    raise RuntimeError(f"ES request failed on {path}: HTTP {resp.status_code}")
                return resp.json()
            except requests.RequestException as exc:
                last_err = type(exc)(f"ES request error on {path}: {type(exc).__name__}")
                print(
                    f"[es] {type(exc).__name__} on {path} (attempt {attempt + 1}/{self.max_retries})",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(min(16.0, 1.0 * (2**attempt)))
        raise RuntimeError(f"ES request exhausted retries on {path}") from last_err


def _project_node(obj: Any, prefix: str) -> Any:
    if prefix in _BODY_ROOTS or prefix.startswith("body.") or prefix.startswith("message."):
        return copy.deepcopy(obj)
    if isinstance(obj, dict):
        if not obj:
            return {}
        out: dict[str, Any] = {}
        for k, v in obj.items():
            key_str = str(k)
            full_path = f"{prefix}.{key_str}" if prefix else key_str
            out[key_str] = _project_node(v, full_path)
        return out
    if isinstance(obj, list):
        if prefix in _KEEP_LIST_PATHS:
            return copy.deepcopy(obj)
        return []
    if prefix in _KEEP_SCALAR_PATHS:
        return obj
    return 0


def project_record(source: Mapping[str, Any]) -> dict[str, Any]:
    """Keep all field paths from ES _source plus values read by fingerprinter and the body."""
    if not isinstance(source, Mapping):
        return {}
    return _project_node(dict(source), "")


def _range_filter(start_iso: str, end_iso: str) -> dict[str, Any]:
    return {"range": {"@timestamp": {"gte": start_iso, "lte": end_iso}}}


def discover_services(
    client: ReadOnlyESClient,
    index: str,
    start_iso: str,
    end_iso: str,
    *,
    service_field: str = "resource.attributes.service.name",
    page_size: int = 1000,
) -> list[tuple[str | None, int]]:
    """Discover every service bucket (including missing_bucket=True) via composite aggregation."""
    buckets_out: list[tuple[str | None, int]] = []
    after_key: dict[str, Any] | None = None
    while True:
        comp: dict[str, Any] = {
            "size": page_size,
            "sources": [{"svc": {"terms": {"field": service_field, "missing_bucket": True}}}],
        }
        if after_key is not None:
            comp["after"] = after_key
        resp = client.call(
            "POST",
            f"/{index}/_search",
            {
                "size": 0,
                "query": _range_filter(start_iso, end_iso),
                "aggs": {"svcs": {"composite": comp}},
            },
        )
        svcs_agg = resp.get("aggregations", {}).get("svcs", {})
        buckets = svcs_agg.get("buckets", [])
        if not buckets:
            break
        for b in buckets:
            svc_val = b.get("key", {}).get("svc")
            buckets_out.append((svc_val, int(b["doc_count"])))
        after_key = svcs_agg.get("after_key")
        if not after_key:
            break
    return buckets_out


def _export_pit_stream(
    client: ReadOnlyESClient,
    index: str,
    query: dict[str, Any],
    out_gz: Path,
    *,
    page_size: int = 10000,
    keep_alive: str = "10m",
    skip_null_body_mutation: bool = False,
) -> int:
    pit_id = client.call("POST", f"/{index}/_pit?keep_alive={keep_alive}")["id"]
    body: dict[str, Any] = {
        "size": page_size,
        "pit": {"id": pit_id, "keep_alive": keep_alive},
        "_source": True,
        "query": query,
        "sort": [{"@timestamp": "asc"}, {"_shard_doc": "asc"}],
        "track_total_hits": False,
    }
    written = 0
    tmp_gz = out_gz.with_suffix(".tmp.gz")
    try:
        with gzip.open(tmp_gz, "wt", encoding="utf-8", compresslevel=1) as fh:
            while True:
                resp = client.call(
                    "POST",
                    "/_search?filter_path=pit_id,hits.hits._source,hits.hits.sort",
                    body,
                )
                hits = resp.get("hits", {}).get("hits", [])
                if not hits:
                    break
                for h in hits:
                    src = h.get("_source") or {}
                    if skip_null_body_mutation and src.get("body") is None and src.get("message") is None:
                        continue
                    proj = project_record(src)
                    fh.write(json.dumps(proj, separators=(",", ":"), ensure_ascii=False) + "\n")
                    written += 1
                body["search_after"] = hits[-1]["sort"]
                body["pit"]["id"] = resp.get("pit_id", body["pit"]["id"])
        os.replace(tmp_gz, out_gz)
    except Exception:
        if tmp_gz.exists():
            tmp_gz.unlink()
        raise
    return written


def _compute_time_slices(start_iso: str, end_iso: str, n_slices: int) -> list[tuple[str, str, bool]]:
    start_dt = _parse_ts(start_iso)
    end_dt = _parse_ts(end_iso)
    total_us = max(1, int((end_dt - start_dt).total_seconds() * 1_000_000))
    slices: list[tuple[str, str, bool]] = []
    for i in range(n_slices):
        s_dt = start_dt + timedelta(microseconds=(total_us * i) // n_slices)
        e_dt = end_dt if i == n_slices - 1 else start_dt + timedelta(microseconds=(total_us * (i + 1)) // n_slices)
        s_str = start_iso if i == 0 else s_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        e_str = end_iso if i == n_slices - 1 else e_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        slices.append((s_str, e_str, i == n_slices - 1))
    return slices


def _merge_sorted_shards(shard_paths: Sequence[Path], dest_gz: Path) -> int:
    def _iter_shard(shard_idx: int, path: Path) -> Iterator[tuple[str, int, int, str]]:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            for line_idx, line in enumerate(fh):
                if not line:
                    continue
                obj = json.loads(line)
                ts = str(obj.get("@timestamp", ""))
                yield (ts, shard_idx, line_idx, line)

    merged_rows = 0
    tmp_dest = dest_gz.with_suffix(".tmp.gz")
    with gzip.open(tmp_dest, "wt", encoding="utf-8") as out_fh:
        iters = [_iter_shard(idx, p) for idx, p in enumerate(shard_paths)]
        for _, _, _, line in heapq.merge(*iters, key=lambda item: (item[0], item[1], item[2])):
            out_fh.write(line)
            merged_rows += 1
    os.replace(tmp_dest, dest_gz)
    return merged_rows


def export_corpus(
    *,
    deploy_conf: Path,
    conf_section: str = "cloud",
    index: str = "logs-generic.otel-*",
    days: int = 14,
    start_iso: str | None = None,
    end_iso: str | None = None,
    service_field: str = "resource.attributes.service.name",
    out_path: Path,
    workers: int = 6,
    page_size: int = 10000,
    composite_page_size: int = 1000,
    time_slices: int = 1,
    _skip_null_body_mutation: bool = False,
) -> dict[str, Any]:
    """Export fixed-window ES records in time order and prove completeness against _count."""
    out_abs = ensure_outside_git_worktree(out_path)
    as_shards_dir = not str(out_abs).endswith(".gz")
    if as_shards_dir:
        ensure_corpus_dir_mode(out_abs)
    else:
        ensure_corpus_dir_mode(out_abs.parent)

    if start_iso is None or end_iso is None:
        manifest_file = (out_abs / "export_manifest.json") if as_shards_dir else None
        if manifest_file and manifest_file.is_file():
            prev = json.loads(manifest_file.read_text(encoding="utf-8"))
            start_iso = prev["start_iso"]
            end_iso = prev["end_iso"]
        else:
            end_dt = datetime.now(timezone.utc)
            start_dt = end_dt - timedelta(days=days)
            end_iso = end_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            start_iso = start_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    base_url, api_key = load_deploy_conf(deploy_conf, section=conf_section)
    client = ReadOnlyESClient(base_url, api_key)

    window_query = _range_filter(start_iso, end_iso)
    cluster_count = int(client.call("POST", f"/{index}/_count", {"query": window_query})["count"])
    buckets = discover_services(
        client,
        index,
        start_iso,
        end_iso,
        service_field=service_field,
        page_size=composite_page_size,
    )
    buckets_sum = sum(cnt for _, cnt in buckets)
    services_map = {("<missing>" if s is None else str(s)): c for s, c in buckets}

    if as_shards_dir and time_slices > 1:
        (out_abs / "export_manifest.json").write_text(
            json.dumps(
                {
                    "index": index,
                    "start_iso": start_iso,
                    "end_iso": end_iso,
                    "cluster_count": cluster_count,
                    "partition_mode": "time_slices",
                    "time_slices": time_slices,
                    "discovered_services_count": len(buckets),
                    "services": services_map,
                },
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )

    use_time_slices = time_slices > 1
    use_per_service = (not use_time_slices) and workers > 1 and len(buckets) > 1 and buckets_sum == cluster_count

    staging_dir: Path | None = None
    try:
        if use_time_slices:
            target_dir = out_abs if as_shards_dir else Path(tempfile.mkdtemp(prefix=".dl_export_", dir=str(out_abs.parent)))
            if not as_shards_dir:
                staging_dir = target_dir
                os.chmod(staging_dir, 0o700)

            slices = _compute_time_slices(start_iso, end_iso, time_slices)

            def _run_slice(idx: int, s_iso: str, e_iso: str, inclusive_end: bool) -> tuple[int, Path, int]:
                shard_file = target_dir / f"part_{idx:04d}.jsonl.gz"
                meta_file = target_dir / f"part_{idx:04d}.meta.json"
                op_end = "lte" if inclusive_end else "lt"
                q = {"range": {"@timestamp": {"gte": s_iso, op_end: e_iso}}}
                expected_cnt = int(client.call("POST", f"/{index}/_count", {"query": q})["count"])
                if (
                    shard_file.is_file()
                    and meta_file.is_file()
                    and not _skip_null_body_mutation
                ):
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    if (
                        meta.get("start_iso") == s_iso
                        and meta.get("end_iso") == e_iso
                        and meta.get("op_end") == op_end
                        and meta.get("written") == expected_cnt
                    ):
                        return idx, shard_file, expected_cnt
                written = 0
                for slice_try in range(3):
                    try:
                        written = _export_pit_stream(
                            client,
                            index,
                            q,
                            shard_file,
                            page_size=page_size,
                            skip_null_body_mutation=_skip_null_body_mutation,
                        )
                        break
                    except Exception as exc:
                        print(
                            f"[export] slice {idx} error (try {slice_try + 1}/3): {type(exc).__name__}: {exc}",
                            file=sys.stderr,
                            flush=True,
                        )
                        if slice_try == 2 or _skip_null_body_mutation:
                            raise
                        time.sleep(2.0 * (slice_try + 1))
                if written != expected_cnt:
                    if shard_file.exists():
                        shard_file.unlink()
                    raise RuntimeError(
                        f"Slice count mismatch for slice={idx}: wrote {written}, _count={expected_cnt}"
                    )
                meta_file.write_text(
                    json.dumps(
                        {
                            "slice": idx,
                            "start_iso": s_iso,
                            "end_iso": e_iso,
                            "op_end": op_end,
                            "written": written,
                        }
                    ),
                    encoding="utf-8",
                )
                return idx, shard_file, written

            results_ts: list[tuple[int, Path, int]] = []
            done_docs = 0
            t_exp = time.time()
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [
                    pool.submit(_run_slice, idx, s_iso, e_iso, inc)
                    for idx, (s_iso, e_iso, inc) in enumerate(slices)
                ]
                for done_cnt, fut in enumerate(as_completed(futs), start=1):
                    res = fut.result()
                    results_ts.append(res)
                    done_docs += res[2]
                    print(
                        f"[export] slice {done_cnt}/{len(slices)} complete ({done_docs}/{cluster_count} docs, {time.time() - t_exp:.1f}s)",
                        file=sys.stderr,
                        flush=True,
                    )

            results_ts.sort(key=lambda item: item[0])
            shard_paths = [r[1] for r in results_ts]
            total_written = sum(r[2] for r in results_ts)
            if total_written != cluster_count:
                raise RuntimeError(
                    f"Export count mismatch: wrote {total_written}, cluster _count={cluster_count}"
                )

            if not as_shards_dir:
                tmp_dest = out_abs.with_suffix(".tmp.gz")
                merged_rows = 0
                with gzip.open(tmp_dest, "wb") as out_fh:
                    for sp in shard_paths:
                        with gzip.open(sp, "rb") as in_fh:
                            while True:
                                chunk = in_fh.read(1024 * 1024)
                                if not chunk:
                                    break
                                merged_rows += chunk.count(b"\n")
                                out_fh.write(chunk)
                os.replace(tmp_dest, out_abs)
                if merged_rows != cluster_count:
                    out_abs.unlink(missing_ok=True)
                    raise RuntimeError(
                        f"Export count mismatch after slice concat: wrote {merged_rows}, cluster _count={cluster_count}"
                    )
                exported_count = merged_rows
            else:
                exported_count = total_written
                (out_abs / "export_manifest.json").write_text(
                    json.dumps(
                        {
                            "index": index,
                            "start_iso": start_iso,
                            "end_iso": end_iso,
                            "cluster_count": cluster_count,
                            "exported_count": exported_count,
                            "partition_mode": "time_slices",
                            "time_slices": time_slices,
                            "discovered_services_count": len(buckets),
                            "services": services_map,
                        },
                        indent=2,
                        sort_keys=True,
                    ),
                    encoding="utf-8",
                )
        elif use_per_service:
            target_dir = out_abs if as_shards_dir else Path(tempfile.mkdtemp(prefix=".dl_export_", dir=str(out_abs.parent)))
            if not as_shards_dir:
                staging_dir = target_dir
                os.chmod(staging_dir, 0o700)

            shard_paths = []
            shard_counts: dict[str, int] = {}

            def _run_bucket(idx: int, svc: str | None, expected_cnt: int) -> tuple[int, Path, int, str]:
                safe_name = "missing_service" if svc is None else "".join(
                    ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in str(svc)
                )
                shard_file = target_dir / f"part_{idx:04d}_{safe_name}.jsonl.gz"
                if svc is None:
                    q = {
                        "bool": {
                            "filter": [window_query],
                            "must_not": [{"exists": {"field": service_field}}],
                        }
                    }
                else:
                    q = {"bool": {"filter": [window_query, {"term": {service_field: svc}}]}}
                written = _export_pit_stream(
                    client,
                    index,
                    q,
                    shard_file,
                    page_size=page_size,
                    skip_null_body_mutation=_skip_null_body_mutation,
                )
                if written != expected_cnt:
                    raise RuntimeError(
                        f"Shard count mismatch for service={svc!r}: wrote {written}, bucket expected {expected_cnt}"
                    )
                return idx, shard_file, written, ("<missing>" if svc is None else str(svc))

            results: list[tuple[int, Path, int, str]] = []
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [
                    pool.submit(_run_bucket, idx, svc, cnt)
                    for idx, (svc, cnt) in enumerate(buckets)
                ]
                for fut in as_completed(futs):
                    results.append(fut.result())

            results.sort(key=lambda item: item[0])
            shard_paths = [r[1] for r in results]
            for _, _, written, svc_label in results:
                shard_counts[svc_label] = written

            total_written = sum(shard_counts.values())
            if total_written != cluster_count:
                raise RuntimeError(
                    f"Export count mismatch: wrote {total_written}, cluster _count={cluster_count}"
                )

            if not as_shards_dir:
                merged_rows = _merge_sorted_shards(shard_paths, out_abs)
                if merged_rows != cluster_count:
                    if out_abs.exists():
                        out_abs.unlink()
                    raise RuntimeError(
                        f"Export count mismatch after merge: wrote {merged_rows}, cluster _count={cluster_count}"
                    )
                exported_count = merged_rows
            else:
                exported_count = total_written
                manifest = {
                    "index": index,
                    "start_iso": start_iso,
                    "end_iso": end_iso,
                    "cluster_count": cluster_count,
                    "exported_count": exported_count,
                    "partition_mode": "per_service",
                    "discovered_services_count": len(buckets),
                    "services": shard_counts,
                }
                (out_abs / "export_manifest.json").write_text(
                    json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
                )
        else:
            target_file = (out_abs / "part_0000_all.jsonl.gz") if as_shards_dir else out_abs
            written = _export_pit_stream(
                client,
                index,
                window_query,
                target_file,
                page_size=page_size,
                skip_null_body_mutation=_skip_null_body_mutation,
            )
            if written != cluster_count:
                if target_file.exists():
                    target_file.unlink()
                raise RuntimeError(
                    f"Export count mismatch: wrote {written}, cluster _count={cluster_count}"
                )
            exported_count = written
            if as_shards_dir:
                manifest = {
                    "index": index,
                    "start_iso": start_iso,
                    "end_iso": end_iso,
                    "cluster_count": cluster_count,
                    "exported_count": exported_count,
                    "partition_mode": "single",
                    "discovered_services_count": len(buckets),
                    "services": services_map,
                }
                (out_abs / "export_manifest.json").write_text(
                    json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
                )
    finally:
        if staging_dir is not None and staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)

    return {
        "index": index,
        "start_iso": start_iso,
        "end_iso": end_iso,
        "cluster_count": cluster_count,
        "exported_count": exported_count,
        "discovered_services_count": len(buckets),
        "services": services_map,
        "out_path": str(out_abs),
    }


def _parse_ts(ts_raw: Any) -> datetime:
    if not isinstance(ts_raw, str) or not ts_raw:
        return datetime(1970, 1, 1, tzinfo=timezone.utc)
    s = ts_raw
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _count_gz_lines(path: Path) -> int:
    total = 0
    with gzip.open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            total += chunk.count(b"\n")
    return total


def _iter_input_records(input_path: Path) -> tuple[int, Iterator[dict[str, Any]], dict[str, Any] | None]:
    if input_path.is_dir():
        shard_files = sorted(input_path.glob("part_*.jsonl.gz"))
        if not shard_files:
            shard_files = sorted(input_path.glob("*.jsonl.gz"))
        if not shard_files:
            raise FileNotFoundError(f"No .jsonl.gz shards found in {input_path}")
        manifest_path = input_path / "export_manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else None
        total = int(manifest["exported_count"]) if manifest and "exported_count" in manifest else sum(
            _count_gz_lines(p) for p in shard_files
        )

        if manifest and manifest.get("partition_mode") == "time_slices":
            def _sequential() -> Iterator[dict[str, Any]]:
                for p in shard_files:
                    with gzip.open(p, "rt", encoding="utf-8") as fh:
                        for line in fh:
                            if not line.strip():
                                continue
                            yield json.loads(line)

            return total, _sequential(), manifest

        def _shard_iter(idx: int, p: Path) -> Iterator[tuple[str, int, int, dict[str, Any]]]:
            with gzip.open(p, "rt", encoding="utf-8") as fh:
                for line_idx, line in enumerate(fh):
                    if not line.strip():
                        continue
                    obj = json.loads(line)
                    yield (str(obj.get("@timestamp", "")), idx, line_idx, obj)

        def _merged() -> Iterator[dict[str, Any]]:
            for _, _, _, obj in heapq.merge(
                *(_shard_iter(i, p) for i, p in enumerate(shard_files)),
                key=lambda item: (item[0], item[1], item[2]),
            ):
                yield obj

        return total, _merged(), manifest

    total = _count_gz_lines(input_path)

    def _single_iter() -> Iterator[dict[str, Any]]:
        with gzip.open(input_path, "rt", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                yield json.loads(line)

    return total, _single_iter(), None


def _digest16(text: str) -> bytes:
    return hashlib.blake2b(text.encode("utf-8"), digest_size=16).digest()


def _heaps_slope(points: Sequence[tuple[int, int]]) -> float | None:
    pts = [(math.log(e), math.log(d)) for e, d in points if e > 0 and d > 0]
    if len(pts) < 2:
        return None
    mx = sum(x for x, _ in pts) / len(pts)
    my = sum(y for _, y in pts) / len(pts)
    den = sum((x - mx) ** 2 for x, _ in pts)
    if den == 0:
        return None
    return round(sum((x - mx) * (y - my) for x, y in pts) / den, 4)


def replay_corpus(
    input_path: Path,
    *,
    release_hours: float = 24.0,
    warmup_hours: float = 24.0,
    tail_fraction: float = 0.2,
    checkpoint_every: int = 100_000,
    min_support: int = 2,
    max_clusters: int = 100_000,
    out_bundle_dir: Path | None = None,
) -> dict[str, Any]:
    """Stream .jsonl.gz corpus in time order through production fingerprint, Drain, widening, and scrubber."""
    if out_bundle_dir is not None:
        ensure_outside_git_worktree(out_bundle_dir)
        ensure_corpus_dir_mode(out_bundle_dir)

    total_events, stream, manifest = _iter_input_records(Path(input_path))
    if total_events == 0:
        raise ValueError(f"Corpus at {input_path} is empty")

    tail_start_idx = max(1, int(total_events * (1.0 - tail_fraction)))
    compiled_masks = drain_engine.compile_mask_rules(None)
    miner = drain_engine.DrainMiner(
        sim_th=0.5,
        depth=4,
        max_children=100,
        max_clusters=max_clusters,
        masking_enabled=False,
    )
    tracker = widening.WideningTracker()

    # Release snapshot state (updated at release boundaries)
    frozen_matcher: drain_engine.TreeMatcher | None = None
    released_full_fps: set[bytes] = set()
    released_src_tpl: set[bytes] = set()
    pending_full_fps: set[bytes] = set()
    pending_src_tpl: set[bytes] = set()

    # Frozen pre-tail snapshot for held-out tail evaluation
    tail_frozen_matcher: drain_engine.TreeMatcher | None = None
    tail_released_full_fps: set[bytes] = set()
    tail_released_src_tpl: set[bytes] = set()
    tail_events = 0
    tail_full_hits = 0
    tail_tpl_hits = 0
    tail_src_tpl_hits = 0

    # Unique key-part sets (16-byte digests keep memory bounded even on cardinality explosion)
    seen_tpl_only: set[bytes] = set()
    seen_tpl_src: set[bytes] = set()
    seen_fset_only: set[bytes] = set()
    seen_src_fset: set[bytes] = set()
    seen_full_fps: set[bytes] = set()

    body_kind_counts: Counter[str] = Counter()
    service_counts: Counter[str] = Counter()
    forced_re_decisions = 0
    auto_carried_widenings = 0

    # Periodic post-warmup stats (Spike 001 comparison)
    pw_events = 0
    pw_full_hits = 0
    pw_tpl_hits = 0

    curve_100k: list[dict[str, Any]] = []
    prev_full_at_cp = 0
    prev_tpl_at_cp = 0

    t0: datetime | None = None
    next_release_h = release_hours
    window_idx = 0
    t_replay_start = time.time()

    def _do_release() -> tuple[drain_engine.TreeMatcher, int]:
        raw_tpls = miner.export_templates()
        raw_tree = miner.export_tree()
        scrub_res = scrubber.scrub_bundle_templates(
            raw_tpls,
            raw_tree,
            min_support=min_support,
            run_conformance_check=True,
        )
        matcher = drain_engine.TreeMatcher(scrub_res.templates, scrub_res.tree)
        released_full_fps.update(pending_full_fps)
        released_src_tpl.update(pending_src_tpl)
        pending_full_fps.clear()
        pending_src_tpl.clear()
        return matcher, len(scrub_res.templates)

    n_processed = 0
    for idx, event in enumerate(stream):
        n_processed = idx + 1
        if n_processed % 500_000 == 0:
            print(
                f"[replay] {n_processed}/{total_events} ({time.time() - t_replay_start:.1f}s) full_fps={len(seen_full_fps)} tpls={len(seen_tpl_only)}",
                file=sys.stderr,
                flush=True,
            )
        ts = _parse_ts(event.get("@timestamp"))
        if t0 is None:
            t0 = ts
        elapsed_h = max(0.0, (ts - t0).total_seconds() / 3600.0)

        while elapsed_h >= next_release_h:
            frozen_matcher, _ = _do_release()
            window_idx += 1
            next_release_h += release_hours

        if idx == tail_start_idx:
            # Freeze pre-tail snapshot before evaluating the held-out tail
            tail_frozen_matcher, _ = _do_release()
            tail_released_full_fps = set(released_full_fps)
            tail_released_src_tpl = set(released_src_tpl)

        fp = fingerprint.compute_fingerprint(event)
        body_kind_counts[fp.body_kind] += 1
        service_counts[fp.source_identity] += 1

        if fp.body_kind == "text" and fp.body_text is not None:
            masked = drain_engine.mask_message(
                fp.body_text, enabled=True, compiled_rules=compiled_masks
            )
            if not masked:
                # If masking produced empty (defensive), treat as structural empty
                resolved_tkey = fp.template_key
                ver = fp.template_version
                full_fp = fp.fingerprint_key
                full_digest = _digest16(full_fp)
                src_tpl_digest = _digest16(f"{fp.source_identity}|{resolved_tkey}@v{ver}")
                is_tpl_hit = False
                is_full_hit = full_digest in released_full_fps
                pending_full_fps.add(full_digest)
                pending_src_tpl.add(src_tpl_digest)
            else:
                matched_id = frozen_matcher.match(masked) if frozen_matcher is not None else None
                if matched_id is not None:
                    resolved_tkey = f"t{matched_id}"
                    state = tracker.get_state(resolved_tkey)
                    ver = state.active_version if state is not None else 1
                    full_fp = fingerprint.format_fingerprint_key(
                        fp.source_identity, fp.fieldset_hash, resolved_tkey, ver
                    )
                    full_digest = _digest16(full_fp)
                    src_tpl_digest = _digest16(f"{fp.source_identity}|{resolved_tkey}@v{ver}")
                    is_tpl_hit = True
                    is_full_hit = full_digest in released_full_fps
                    if not is_full_hit:
                        pending_full_fps.add(full_digest)
                    if src_tpl_digest not in released_src_tpl:
                        pending_src_tpl.add(src_tpl_digest)
                else:
                    # Miss -> central miner learns
                    res = miner.add_log_message(masked)
                    resolved_tkey = f"t{res['cluster_id']}"
                    fp_base = f"{fp.source_identity}|{fp.fieldset_hash}|{resolved_tkey}"
                    if res["change_type"] == "cluster_created":
                        tracker.register_template(resolved_tkey, res["template_tokens"], version=1)
                    elif res["change_type"] == "cluster_template_changed":
                        dec = tracker.record_widening(
                            fingerprint_base=fp_base,
                            template_key=resolved_tkey,
                            old_tokens=res["prev_template_tokens"],
                            new_tokens=res["template_tokens"],
                            window_id=f"w{window_idx}",
                            # The replay binds no flows, so a widening here absorbs no flow's
                            # events: this measures structural widening risk only (I10 is phase 2).
                            absorbed_flows=[],
                        )
                        if dec.auto_carried:
                            auto_carried_widenings += 1
                        else:
                            forced_re_decisions += 1
                    state = tracker.get_state(resolved_tkey)
                    ver = state.active_version if state is not None else 1
                    full_fp = fingerprint.format_fingerprint_key(
                        fp.source_identity, fp.fieldset_hash, resolved_tkey, ver
                    )
                    full_digest = _digest16(full_fp)
                    src_tpl_digest = _digest16(f"{fp.source_identity}|{resolved_tkey}@v{ver}")
                    is_tpl_hit = False
                    is_full_hit = False
                    pending_full_fps.add(full_digest)
                    pending_src_tpl.add(src_tpl_digest)

                # Evaluate held-out tail against frozen pre-tail snapshot
                if idx >= tail_start_idx:
                    tail_events += 1
                    t_mid = tail_frozen_matcher.match(masked) if tail_frozen_matcher is not None else None
                    if t_mid is not None:
                        tail_tpl_hits += 1
                        t_key = f"t{t_mid}"
                        t_state = tracker.get_state(t_key)
                        t_ver = t_state.active_version if t_state is not None else 1
                        t_src_tpl = _digest16(f"{fp.source_identity}|{t_key}@v{t_ver}")
                        if t_src_tpl in tail_released_src_tpl:
                            tail_src_tpl_hits += 1
                        t_full = _digest16(
                            fingerprint.format_fingerprint_key(
                                fp.source_identity, fp.fieldset_hash, t_key, t_ver
                            )
                        )
                        if t_full in tail_released_full_fps:
                            tail_full_hits += 1
        else:
            # empty or structured body
            resolved_tkey = fp.template_key
            ver = fp.template_version
            full_fp = fp.fingerprint_key
            full_digest = _digest16(full_fp)
            src_tpl_digest = _digest16(f"{fp.source_identity}|{resolved_tkey}@v{ver}")
            is_tpl_hit = src_tpl_digest in released_src_tpl
            is_full_hit = full_digest in released_full_fps
            if not is_full_hit:
                pending_full_fps.add(full_digest)
            if src_tpl_digest not in released_src_tpl:
                pending_src_tpl.add(src_tpl_digest)

            if idx >= tail_start_idx:
                tail_events += 1
                if src_tpl_digest in tail_released_src_tpl:
                    tail_tpl_hits += 1
                    tail_src_tpl_hits += 1
                if full_digest in tail_released_full_fps:
                    tail_full_hits += 1

        if elapsed_h >= warmup_hours:
            pw_events += 1
            if is_full_hit:
                pw_full_hits += 1
            if is_tpl_hit:
                pw_tpl_hits += 1

        seen_tpl_only.add(_digest16(f"{resolved_tkey}@v{ver}"))
        seen_tpl_src.add(_digest16(f"{fp.source_identity}|{resolved_tkey}@v{ver}"))
        seen_fset_only.add(_digest16(fp.fieldset_hash))
        seen_src_fset.add(_digest16(f"{fp.source_identity}|{fp.fieldset_hash}"))
        seen_full_fps.add(full_digest)

        if checkpoint_every > 0 and (n_processed % checkpoint_every == 0):
            cur_full = len(seen_full_fps)
            cur_tpl = len(seen_tpl_only)
            curve_100k.append(
                {
                    "events": n_processed,
                    "unique_full_fps": cur_full,
                    "new_full_fps_in_bucket": cur_full - prev_full_at_cp,
                    "template_only": cur_tpl,
                    "new_templates_in_bucket": cur_tpl - prev_tpl_at_cp,
                    "template_plus_source": len(seen_tpl_src),
                    "fieldset_only": len(seen_fset_only),
                    "source_plus_fieldset": len(seen_src_fset),
                }
            )
            prev_full_at_cp = cur_full
            prev_tpl_at_cp = cur_tpl

    if not curve_100k or curve_100k[-1]["events"] != n_processed:
        cur_full = len(seen_full_fps)
        cur_tpl = len(seen_tpl_only)
        curve_100k.append(
            {
                "events": n_processed,
                "unique_full_fps": cur_full,
                "new_full_fps_in_bucket": cur_full - prev_full_at_cp,
                "template_only": cur_tpl,
                "new_templates_in_bucket": cur_tpl - prev_tpl_at_cp,
                "template_plus_source": len(seen_tpl_src),
                "fieldset_only": len(seen_fset_only),
                "source_plus_fieldset": len(seen_src_fset),
            }
        )

    # Final scrub & safety checks (zero empty tokens, zero detected PII literals)
    final_raw_tpls = miner.export_templates()
    final_raw_tree = miner.export_tree()
    final_scrub = scrubber.scrub_bundle_templates(
        final_raw_tpls,
        final_raw_tree,
        min_support=min_support,
        run_conformance_check=True,
    )

    empty_token_violations = 0
    # SELF-CONSISTENCY CHECK ONLY: this re-runs the same classifier the scrubber just used
    # on the scrubber's own output, so it is 0 by construction. It proves the scrub pass is
    # idempotent, not that PII is absent. Independent evidence needs a separate detector
    # or labelled data.
    classifier_rerun_hits_on_scrubbed_output = 0
    for tpl in final_scrub.templates:
        try:
            drain_engine.validate_non_empty_tokens(tpl["tokens"], context="final_scrub")
        except ValueError:
            empty_token_violations += 1
        for tok in tpl["tokens"]:
            if scrubber.classify_literal_pii(tok) is not None:
                classifier_rerun_hits_on_scrubbed_output += 1

    promo_by_reason = Counter(p.reason for p in final_scrub.promotions)
    templates_awaiting_approval = sum(
        1 for s in tracker.all_states().values() if s.awaiting_approval
    )

    full_curve_pts = [(pt["events"], pt["unique_full_fps"]) for pt in curve_100k]
    second_half_pts = [pt for pt in full_curve_pts if pt[0] >= n_processed / 2]
    tpl_curve_pts = [(pt["events"], pt["template_only"]) for pt in curve_100k]
    tpl_second_half = [pt for pt in tpl_curve_pts if pt[0] >= n_processed / 2]

    summary: dict[str, Any] = {
        "records_total": n_processed,
        "records_by_body_kind": {
            "text": int(body_kind_counts.get("text", 0)),
            "empty": int(body_kind_counts.get("empty", 0)),
            "structured": int(body_kind_counts.get("structured", 0)),
        },
        "services_count": len(service_counts),
        "services": dict(sorted(service_counts.items())),
        "unique_fingerprints": len(seen_full_fps),
        "fingerprints_by_key_part": {
            "template_only": len(seen_tpl_only),
            "template_plus_source": len(seen_tpl_src),
            "fieldset_only": len(seen_fset_only),
            "source_plus_fieldset": len(seen_src_fset),
            "full_key_with_fieldset": len(seen_full_fps),
        },
        "new_fingerprints_per_100k": curve_100k,
        "heaps_slope": {
            "full_key_all": _heaps_slope(full_curve_pts),
            "full_key_second_half": _heaps_slope(second_half_pts),
            "template_only_all": _heaps_slope(tpl_curve_pts),
            "template_only_second_half": _heaps_slope(tpl_second_half),
        },
        "widening": {
            "raw_transitions": tracker.raw_widening_transitions,
            "widening_events": tracker.total_distinct_window_events(),
            "forced_re_decisions": forced_re_decisions,
            "auto_carried_widenings": auto_carried_widenings,
            "templates_awaiting_approval": templates_awaiting_approval,
        },
        "scrubbing": {
            "raw_drain_clusters": len(final_raw_tpls),
            "kept_templates": len(final_scrub.templates),
            "promoted_tokens": len(final_scrub.promotions),
            "promotions_by_reason": dict(sorted(promo_by_reason.items())),
            "withheld_singletons": len(final_scrub.withheld_ids),
            "detectors_run": [
                "email",
                "ip_literal",
                "luhn_pan",
                "secret_prefix",
                "secret_kv",
                "high_entropy",
            ],
        },
        "empty_token_violations": empty_token_violations,
        "scrubber_idempotence_classifier_rerun_hits": classifier_rerun_hits_on_scrubbed_output,
        # Legacy alias (same value, same circularity). Kept only because
        # test_decision_corpus_replay.py still reads it; remove once that test is updated.
        "detected_pii_literals_remaining": classifier_rerun_hits_on_scrubbed_output,
        "held_out_tail": {
            "tail_fraction": tail_fraction,
            "tail_events": tail_events,
            "full_key_hit_rate": round(tail_full_hits / tail_events, 6) if tail_events else None,
            "template_plus_source_hit_rate": round(tail_src_tpl_hits / tail_events, 6) if tail_events else None,
            "template_only_hit_rate": round(tail_tpl_hits / tail_events, 6) if tail_events else None,
        },
        "post_warmup": {
            "warmup_hours": warmup_hours,
            "release_hours": release_hours,
            "events": pw_events,
            "full_key_hit_rate": round(pw_full_hits / pw_events, 6) if pw_events else None,
            "template_hit_rate": round(pw_tpl_hits / pw_events, 6) if pw_events else None,
        },
    }
    if out_bundle_dir is not None:
        (out_bundle_dir / "templates.json").write_text(
            json.dumps(final_scrub.templates, indent=2, sort_keys=True), encoding="utf-8"
        )
        (out_bundle_dir / "tree.json").write_text(
            json.dumps(final_scrub.tree, indent=2, sort_keys=True), encoding="utf-8"
        )

    if manifest:
        summary["cluster_count"] = manifest.get("cluster_count")
        summary["exported_count"] = manifest.get("exported_count")
        summary["window"] = {
            "index": manifest.get("index"),
            "start_iso": manifest.get("start_iso"),
            "end_iso": manifest.get("end_iso"),
        }
    return summary


def run_corpus_jruby_parity(
    input_path: Path,
    *,
    bundle_dir: Path | None = None,
    sample_per_bucket: int = 20,
    max_total_sample: int = 1200,
) -> dict[str, Any]:
    """Sample stratified events across services and body kinds and verify Python == JRuby snapshot_route.rb parity."""
    from PipelineManager.decision_layer import bundle_compiler, conformance

    total_events, stream, _ = _iter_input_records(Path(input_path))
    samples_by_bucket: dict[tuple[str, str], list[dict[str, Any]]] = {}
    bucket_counts: Counter[tuple[str, str]] = Counter()
    stride = max(1, total_events // 600_000) if total_events > 600_000 else 1

    # Reservoir sample per (service_identity, body_kind) in bounded memory
    rng_seed = 20261221
    rng = __import__("random").Random(rng_seed)
    for ev_idx, ev in enumerate(stream):
        if stride > 1 and (ev_idx % stride) != 0:
            continue
        fp = fingerprint.compute_fingerprint(ev)
        bkey = (fp.source_identity, fp.body_kind)
        bucket_counts[bkey] += 1
        cnt = bucket_counts[bkey]
        bucket = samples_by_bucket.setdefault(bkey, [])
        if len(bucket) < sample_per_bucket:
            bucket.append(ev)
        else:
            j = rng.randrange(cnt)
            if j < sample_per_bucket:
                bucket[j] = ev

    sampled: list[dict[str, Any]] = []
    for bkey in sorted(samples_by_bucket):
        sampled.extend(samples_by_bucket[bkey])
    if len(sampled) > max_total_sample:
        rng.shuffle(sampled)
        sampled = sampled[:max_total_sample]

    if bundle_dir is not None and (bundle_dir / "templates.json").is_file() and (bundle_dir / "tree.json").is_file():
        templates = json.loads((bundle_dir / "templates.json").read_text(encoding="utf-8"))
        tree = json.loads((bundle_dir / "tree.json").read_text(encoding="utf-8"))
    else:
        miner = drain_engine.DrainMiner(sim_th=0.5, depth=4, max_children=100, masking_enabled=True)
        for ev in sampled:
            fp = fingerprint.compute_fingerprint(ev)
            if fp.body_kind == "text" and fp.body_text:
                miner.add_log_message(fp.body_text)
        scrub = scrubber.scrub_bundle_templates(miner.export_templates(), miner.export_tree(), min_support=1)
        templates = scrub.templates
        tree = scrub.tree

    registry = contracts.SinkRegistry(
        [
            contracts.SinkDefinition(id="es_main", kind="elasticsearch"),
            contracts.SinkDefinition(id="s3_std", kind="s3", provider="s3", vault=False),
        ]
    )
    flows = [
        contracts.FlowDefinition(flow="ops_high", precedence=10, out={"es_main": "logs-ops-high"}),
        contracts.FlowDefinition(flow="archive_flow", precedence=20, out={"s3_std": "std"}),
    ]
    bindings: list[bundle_compiler.BindingSpec] = []
    seen_bind: set[str] = set()
    for idx, ev in enumerate(sampled):
        log_ev = dict(ev)
        existing_log = dict(log_ev.get("log", {})) if isinstance(log_ev.get("log"), dict) else {}
        existing_log["file"] = {"path": "/data/events.ndjson"}
        log_ev["log"] = existing_log
        fp = fingerprint.compute_fingerprint(log_ev)
        if fp.body_kind == "text" and fp.body_text:
            masked = drain_engine.mask_message(fp.body_text, enabled=True)
            tm = drain_engine.TreeMatcher(templates, tree)
            tid = tm.match(masked) if masked else None
            if tid is not None:
                fp_key = fingerprint.format_fingerprint_key(
                    fp.source_identity, fp.fieldset_hash, f"t{tid}", 1
                )
            else:
                fp_key = None
        else:
            fp_key = fp.fingerprint_key
        if fp_key and fp_key not in seen_bind:
            seen_bind.add(fp_key)
            bindings.append(
                bundle_compiler.BindingSpec(
                    fingerprint_key=fp_key,
                    flow="ops_high" if idx % 2 == 0 else "archive_flow",
                )
            )

    masks = {
        "whitespace": drain_engine.WHITESPACE_CLASS,
        "rules": [list(r) for r in drain_engine.DEFAULT_MASKING_RULES],
    }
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
    conformance_bytes = conformance.generate_conformance_json(compiled_files)
    engine_id = conformance.pipeline_render.compute_engine_id(
        conformance._SNAPSHOT_ROUTE_RB.read_bytes(),
        conformance._ACTIONS_RB.read_bytes(),
    )
    rt = conformance.detect_container_runtime()
    container_name = f"dl_corpus_parity_{os.getpid()}_{int(time.time())}"

    work = Path(tempfile.mkdtemp(prefix="dl_corpus_parity_"))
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
        conformance._stage_engine(rel_dir, engine_id, conformance._SNAPSHOT_ROUTE_RB, conformance._ACTIONS_RB)
        rel_name = conformance._write_release_dir(
            rel_dir, 1, compiled_files, engine_id, ["es_main", "s3_std"], conformance_bytes
        )
        conformance._swap_current(rel_dir, rel_name)

        with (data_dir / "events.ndjson").open("w", encoding="utf-8") as fh:
            for idx, ev in enumerate(sampled):
                row = dict(ev)
                row["seq_idx"] = idx
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")

        conf_text = f"""
input {{
  file {{
    path => "/data/events.ndjson"
    mode => "read"
    sincedb_path => "/dev/null"
    codec => json {{ ecs_compatibility => "disabled" }}
    file_completed_action => "log"
    file_completed_log_path => "/tmp/done_corpus_parity.log"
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
      event.set("source_identity", dl["source_identity"])
      event.set("fieldset_hash", dl["fieldset_hash"])
      event.set("template_key", dl["template_key"])
      event.set("fp", event.get("[@metadata][fp]"))
      event.set("flow", d["flow"])
    '
  }}
}}
output {{
  file {{
    path => "/out/parity.ndjson"
    codec => json_lines
  }}
}}
"""
        (conf_dir / "parity.conf").write_text(conf_text, encoding="utf-8")
        proc = subprocess.run(
            [
                rt,
                "run",
                "--rm",
                "--name",
                container_name,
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
                conformance.LOGSTASH_IMAGE,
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
        if proc.returncode != 0:
            raise RuntimeError(f"Logstash parity container failed: {proc.stderr[-1000:]}")

        jruby_by_idx: dict[int, dict[str, Any]] = {}
        for line in (out_dir / "parity.ndjson").read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            doc = json.loads(line)
            jruby_by_idx[int(doc["seq_idx"])] = doc

        if len(jruby_by_idx) != len(sampled):
            raise RuntimeError(f"Expected {len(sampled)} JRuby outputs, got {len(jruby_by_idx)}")

        mismatches = 0
        by_body_kind: Counter[str] = Counter()
        services_covered: set[str] = set()
        for idx, ev in enumerate(sampled):
            py_ev = dict(ev)
            existing_log = dict(py_ev.get("log", {})) if isinstance(py_ev.get("log"), dict) else {}
            existing_log["file"] = {"path": "/data/events.ndjson"}
            py_ev["log"] = existing_log
            py_ev["seq_idx"] = idx
            exp = conformance._compute_expected(compiled, py_ev)
            got = jruby_by_idx[idx]
            exp_fp_meta = None if exp["template_key"] == "t_pending" else exp["fingerprint_key"]
            fp_obj = fingerprint.compute_fingerprint(py_ev)
            by_body_kind[fp_obj.body_kind] += 1
            services_covered.add(fp_obj.source_identity)
            ok = (
                got.get("source_identity") == exp["source_identity"]
                and got.get("fieldset_hash") == exp["fieldset_hash"]
                and got.get("template_key") == exp["template_key"]
                and got.get("fp") == exp_fp_meta
                and got.get("flow") == exp["flow"]
            )
            if not ok:
                mismatches += 1

        return {
            "sample_total": len(sampled),
            "by_body_kind": dict(sorted(by_body_kind.items())),
            "services_covered": len(services_covered),
            "mismatches": mismatches,
            "engine_id": engine_id,
        }
    finally:
        subprocess.run([rt, "rm", "-f", container_name], capture_output=True)
        shutil.rmtree(work, ignore_errors=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export and replay mixed OTel corpus through decision_layer.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_exp = sub.add_parser("export", help="Export fixed-window OTel records from ES (read-only).")
    p_exp.add_argument("--deploy-conf", type=Path, required=True, help="Path to deploy-agents.conf (outside repo).")
    p_exp.add_argument("--conf-section", default="cloud")
    p_exp.add_argument("--index", default="logs-generic.otel-*")
    p_exp.add_argument("--days", type=int, default=14)
    p_exp.add_argument("--start-iso", default=None)
    p_exp.add_argument("--end-iso", default=None)
    p_exp.add_argument("--service-field", default="resource.attributes.service.name")
    p_exp.add_argument("--out", type=Path, default=None, help="Output .jsonl.gz file or directory (outside git).")
    p_exp.add_argument("--workers", type=int, default=6)
    p_exp.add_argument("--page-size", type=int, default=10000)
    p_exp.add_argument("--time-slices", type=int, default=1)

    p_rep = sub.add_parser("replay", help="Replay exported .jsonl.gz or shard dir through decision_layer.")
    p_rep.add_argument("input_path", type=Path)
    p_rep.add_argument("--release-hours", type=float, default=24.0)
    p_rep.add_argument("--warmup-hours", type=float, default=24.0)
    p_rep.add_argument("--tail-fraction", type=float, default=0.2)
    p_rep.add_argument("--checkpoint-every", type=int, default=100_000)
    p_rep.add_argument("--min-support", type=int, default=2)
    p_rep.add_argument("--max-clusters", type=int, default=100_000)
    p_rep.add_argument("--out-bundle-dir", type=Path, default=None)
    p_rep.add_argument("--out-summary", type=Path, default=None)

    p_par = sub.add_parser("parity-sample", help="Run JRuby parity check on a stratified sample of the exported corpus.")
    p_par.add_argument("input_path", type=Path)
    p_par.add_argument("--bundle-dir", type=Path, default=None)
    p_par.add_argument("--sample-per-bucket", type=int, default=20)
    p_par.add_argument("--max-total-sample", type=int, default=1200)

    args = parser.parse_args(argv)
    if args.cmd == "export":
        out_path = args.out or (default_corpus_root() / "otel_14d.jsonl.gz")
        meta = export_corpus(
            deploy_conf=args.deploy_conf,
            conf_section=args.conf_section,
            index=args.index,
            days=args.days,
            start_iso=args.start_iso,
            end_iso=args.end_iso,
            service_field=args.service_field,
            out_path=out_path,
            workers=args.workers,
            page_size=args.page_size,
            time_slices=args.time_slices,
        )
        print(json.dumps(meta, indent=2, sort_keys=True))
        return 0

    if args.cmd == "replay":
        summary = replay_corpus(
            args.input_path,
            release_hours=args.release_hours,
            warmup_hours=args.warmup_hours,
            tail_fraction=args.tail_fraction,
            checkpoint_every=args.checkpoint_every,
            min_support=args.min_support,
            max_clusters=args.max_clusters,
            out_bundle_dir=args.out_bundle_dir,
        )
        rendered = json.dumps(summary, indent=2, sort_keys=True)
        if args.out_summary is not None:
            args.out_summary.parent.mkdir(parents=True, exist_ok=True)
            args.out_summary.write_text(rendered + "\n", encoding="utf-8")
        print(rendered)
        return 0

    if args.cmd == "parity-sample":
        parity = run_corpus_jruby_parity(
            args.input_path,
            bundle_dir=args.bundle_dir,
            sample_per_bucket=args.sample_per_bucket,
            max_total_sample=args.max_total_sample,
        )
        print(json.dumps(parity, indent=2, sort_keys=True))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
