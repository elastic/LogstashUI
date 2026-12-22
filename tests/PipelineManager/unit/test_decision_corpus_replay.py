#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Unit and tracer tests for bin/decision_layer_corpus_replay.py (FPR-01, FPR-03, PRIV-01)."""

from __future__ import annotations

import gzip
import http.server
import json
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
BIN_DIR = REPO_ROOT / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

from PipelineManager.decision_layer import fingerprint  # noqa: E402


class _MockESHandler(http.server.BaseHTTPRequestHandler):
    docs: list[dict[str, Any]] = []
    override_count: int | None = None
    max_composite_page: int = 7

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _matches(self, doc: dict[str, Any], query: dict[str, Any]) -> bool:
        if not query or "match_all" in query:
            return True
        if "range" in query:
            ts_spec = query["range"].get("@timestamp", {})
            ts = doc["@timestamp"]
            if "gte" in ts_spec and ts < ts_spec["gte"]:
                return False
            if "lt" in ts_spec and ts >= ts_spec["lt"]:
                return False
            if "lte" in ts_spec and ts > ts_spec["lte"]:
                return False
            return True
        if "bool" in query:
            b = query["bool"]
            for flt in b.get("filter", []):
                if not self._matches(doc, flt):
                    return False
            for mn in b.get("must_not", []):
                if self._matches(doc, mn):
                    return False
            return True
        if "term" in query:
            for field, val in query["term"].items():
                got = fingerprint.get_nested_value(doc, field)
                if got != val:
                    return False
            return True
        if "exists" in query:
            field = query["exists"]["field"]
            got = fingerprint.get_nested_value(doc, field)
            return got is not fingerprint.MISSING and got is not None
        return True

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        path = self.path.split("?", 1)[0]

        if path.endswith("/_pit"):
            self._send_json({"id": "pit-mock-1"})
            return

        if path.endswith("/_count"):
            if self.override_count is not None:
                self._send_json({"count": self.override_count})
                return
            q = body.get("query", {})
            cnt = sum(1 for d in self.docs if self._matches(d, q))
            self._send_json({"count": cnt})
            return

        if path.endswith("/_search"):
            q = body.get("query", {})
            matched = [d for d in self.docs if self._matches(d, q)]
            aggs = body.get("aggs")
            if aggs and "svcs" in aggs:
                comp = aggs["svcs"]["composite"]
                src_spec = comp["sources"][0]["svc"]["terms"]
                field = src_spec["field"]
                req_size = min(int(comp.get("size", 1000)), self.max_composite_page)
                after = (comp.get("after") or {}).get("svc")
                counts: dict[str | None, int] = {}
                for d in matched:
                    val = fingerprint.get_nested_value(d, field)
                    key = None if val is fingerprint.MISSING else val
                    counts[key] = counts.get(key, 0) + 1
                # ES sorts None (missing_bucket) last or first; sort strings then None
                sorted_keys = sorted([k for k in counts if k is not None])
                if None in counts:
                    sorted_keys.append(None)
                if "after" in comp and comp["after"] is not None:
                    if after is None:
                        sorted_keys = []
                    else:
                        sorted_keys = [k for k in sorted_keys if k is None or k > after]
                page_keys = sorted_keys[:req_size]
                buckets = [{"key": {"svc": k}, "doc_count": counts[k]} for k in page_keys]
                resp: dict[str, Any] = {"hits": {"hits": []}, "aggregations": {"svcs": {"buckets": buckets}}}
                if page_keys and len(sorted_keys) > len(page_keys):
                    resp["aggregations"]["svcs"]["after_key"] = {"svc": page_keys[-1]}
                self._send_json(resp)
                return

            # PIT paged search
            ordered = sorted(
                enumerate(matched),
                key=lambda item: (item[1]["@timestamp"], item[0]),
            )
            sa = body.get("search_after")
            if sa is not None:
                ordered = [item for item in ordered if [item[1]["@timestamp"], item[0]] > sa]
            size = int(body.get("size", 10))
            page = ordered[:size]
            hits = [
                {
                    "_id": str(idx),
                    "_source": doc,
                    "sort": [doc["@timestamp"], idx],
                }
                for idx, doc in page
            ]
            self._send_json({"pit_id": "pit-mock-2", "hits": {"hits": hits}})
            return

        self.send_response(404)
        self.end_headers()

    def _send_json(self, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def _start_mock_es(docs: list[dict[str, Any]], *, override_count: int | None = None):
    class Handler(_MockESHandler):
        pass

    Handler.docs = docs
    Handler.override_count = override_count
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server


def _write_conf(tmp_path: Path, port: int) -> Path:
    conf = tmp_path / "deploy.conf"
    conf.write_text(
        f"[cloud]\nurl = http://127.0.0.1:{port}\nkey = secret-test-key-never-print\n",
        encoding="utf-8",
    )
    return conf


def _make_synthetic_docs() -> list[dict[str, Any]]:
    base = datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc)
    docs: list[dict[str, Any]] = []
    # 40 services so composite pagination (page size 7) is exercised thoroughly
    for i in range(40):
        ts = (base + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ")
        docs.append(
            {
                "@timestamp": ts,
                "resource": {
                    "attributes": {
                        "service.name": f"svc-{i:02d}",
                        "host.name": f"host-{i}",
                        "k8s.pod.name": f"pod-{i}-xyz",
                    }
                },
                "trace_id": f"trace-{i:08x}",
                "span_id": f"span-{i:04x}",
                "body": {"text": f"Processed request {100 + i} from 10.0.0.{(i % 250) + 1}"},
                "attributes": {
                    "surprise_custom_attr": f"private-val-{i}",
                    "nested": {"extra_flag": True},
                },
            }
        )
    # No-service records, null body, empty body, whitespace body, and structured body
    extra_specs = [
        # No service name, null body
        {
            "@timestamp": (base + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "otel": {"scope": {"name": "io.nosvc"}},
            "body": None,
            "attributes": {"unregistered_key": "val1"},
        },
        # Empty string body
        {
            "@timestamp": (base + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "resource": {"attributes": {"service.name": "svc-00"}},
            "body": {"text": ""},
            "attributes": {"heartbeat": True},
        },
        # Whitespace-only body
        {
            "@timestamp": (base + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "resource": {"attributes": {"service.name": "svc-00"}},
            "body": {"text": "   	\u00a0  "},
            "attributes": {"heartbeat": True},
        },
        # Missing body completely
        {
            "@timestamp": (base + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "resource": {"attributes": {"service.name": "svc-01"}},
            "event": {"name": "span.event"},
            "attributes": {"code": 200},
        },
        # Structured dict body
        {
            "@timestamp": (base + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "resource": {"attributes": {"service.name": "svc-02"}},
            "body": {"order_id": 55, "items": [{"sku": "A"}], "nested": {"ok": True}},
            "attributes": {"region": "us-east"},
        },
    ]
    docs.extend(extra_specs)
    return docs


def test_exporter_40_services_all_body_kinds_and_all_field_paths(tmp_path: Path):
    import decision_layer_corpus_replay as dlcr

    docs = _make_synthetic_docs()
    server = _start_mock_es(docs)
    try:
        conf = _write_conf(tmp_path, server.server_address[1])
        out_dir = tmp_path / "outside_corpus"
        out_dir.mkdir(mode=0o700)
        out_file = out_dir / "export.jsonl.gz"

        meta = dlcr.export_corpus(
            deploy_conf=conf,
            index="logs-generic.otel-*",
            start_iso="2026-12-09T00:00:00Z",
            end_iso="2026-12-12T00:00:00Z",
            out_path=out_file,
            workers=4,
            page_size=5,
        )
        assert meta["cluster_count"] == len(docs) == 45
        assert meta["exported_count"] == 45
        # All 40 services + missing-service bucket discovered
        assert meta["discovered_services_count"] == 41

        exported_rows = []
        with gzip.open(out_file, "rt", encoding="utf-8") as fh:
            for line in fh:
                exported_rows.append(json.loads(line))
        assert len(exported_rows) == 45

        # Time-ordered check
        timestamps = [r["@timestamp"] for r in exported_rows]
        assert timestamps == sorted(timestamps)

        # Fingerprint parity between raw ES _source and exported projected record
        for raw, proj in zip(
            sorted(docs, key=lambda d: d["@timestamp"]),
            exported_rows,
        ):
            fp_raw = fingerprint.compute_fingerprint(raw)
            fp_proj = fingerprint.compute_fingerprint(proj)
            assert fp_proj == fp_raw

        # Unknown attribute field path preserved while non-fingerprinter value is stripped
        svc0_text_rows = [
            r for r in exported_rows
            if fingerprint.get_nested_value(r, "resource.attributes.service.name") == "svc-00"
            and isinstance(r.get("body"), dict)
            and r["body"].get("text", "").startswith("Processed request")
        ]
        assert len(svc0_text_rows) == 1
        row0 = svc0_text_rows[0]
        assert "surprise_custom_attr" in row0["attributes"]
        assert row0["attributes"]["surprise_custom_attr"] != "private-val-0"
        assert "extra_flag" in row0["attributes"]["nested"]
    finally:
        server.shutdown()


def test_exporter_fails_on_count_mismatch_and_null_skip_mutation(tmp_path: Path):
    import decision_layer_corpus_replay as dlcr

    docs = _make_synthetic_docs()
    # 1. Server reports mismatched _count
    server = _start_mock_es(docs, override_count=len(docs) + 1)
    try:
        conf = _write_conf(tmp_path, server.server_address[1])
        out_file = tmp_path / "mismatch.jsonl.gz"
        with pytest.raises(RuntimeError, match="count mismatch"):
            dlcr.export_corpus(
                deploy_conf=conf,
                index="logs-generic.otel-*",
                start_iso="2026-12-09T00:00:00Z",
                end_iso="2026-12-12T00:00:00Z",
                out_path=out_file,
                workers=2,
            )
        assert not out_file.exists()
    finally:
        server.shutdown()

    # 2. Mutation proof: restoring Spike 001's "skip if body is None" causes count check to go red
    server2 = _start_mock_es(docs)
    try:
        conf = _write_conf(tmp_path, server2.server_address[1])
        out_file2 = tmp_path / "mutation.jsonl.gz"
        with pytest.raises(RuntimeError, match="count mismatch"):
            dlcr.export_corpus(
                deploy_conf=conf,
                index="logs-generic.otel-*",
                start_iso="2026-12-09T00:00:00Z",
                end_iso="2026-12-12T00:00:00Z",
                out_path=out_file2,
                workers=1,
                _skip_null_body_mutation=True,
            )
        assert not out_file2.exists()
    finally:
        server2.shutdown()


def test_exporter_refuses_output_inside_git_working_tree(tmp_path: Path):
    import decision_layer_corpus_replay as dlcr

    # Inside this repository
    bad_repo_out = REPO_ROOT / ".planning" / "should_never_exist.jsonl.gz"
    with pytest.raises(ValueError, match="git working tree"):
        dlcr.ensure_outside_git_worktree(bad_repo_out)

    # Inside a newly initialized temporary git repo
    fake_repo = tmp_path / "fake_git"
    fake_repo.mkdir()
    subprocess.run(["git", "init", "-q", str(fake_repo)], check=True)
    with pytest.raises(ValueError, match="git working tree"):
        dlcr.ensure_outside_git_worktree(fake_repo / "sub" / "out.jsonl.gz")


def test_tracer_replay_volatile_fields_widening_scrubber_and_no_free_text(tmp_path: Path):
    import decision_layer_corpus_replay as dlcr

    corpus_dir = tmp_path / "replay_corpus"
    corpus_dir.mkdir(mode=0o700)
    data_path = corpus_dir / "stream.jsonl.gz"

    base = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
    events: list[dict[str, Any]] = []
    # 20 events with varying volatile host/pod/trace/pid fields -> must produce ONLY 1 unique fingerprint!
    for i in range(20):
        events.append(
            {
                "@timestamp": (base + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "resource": {
                    "attributes": {
                        "service.name": "checkout",
                        "k8s.pod.name": f"checkout-pod-{i}",
                        "host.name": f"node-{i % 5}",
                    }
                },
                "trace_id": f"trace-{i:016x}",
                "span_id": f"span-{i:08x}",
                "container": {"id": f"ctr-{i}"},
                "process": {"pid": 1000 + i},
                "body": {"text": f"Checkout succeeded for order {100 + i}"},
                "attributes": {"http.status_code": 200},
            }
        )

    # Day 2 (after 24h release): same template + widening + PII email + singleton + empty + structured
    events.extend(
        [
            # Hit on frozen snapshot from day 1
            {
                "@timestamp": (base + timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "resource": {"attributes": {"service.name": "checkout", "k8s.pod.name": "checkout-pod-99"}},
                "trace_id": "trace-9999",
                "body": {"text": "Checkout succeeded for order 999"},
                "attributes": {"http.status_code": 200},
            },
            # Safe widening + PII literal promotion (same token 0, differing stage token -> cluster support 2 with literal email)
            {
                "@timestamp": (base + timedelta(hours=25, minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "resource": {"attributes": {"service.name": "auth"}},
                "body": {"text": "AuthLogin stageOne user bob@example.com succeeded"},
                "attributes": {"ok": True},
            },
            {
                "@timestamp": (base + timedelta(hours=25, minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "resource": {"attributes": {"service.name": "auth"}},
                "body": {"text": "AuthLogin stageTwo user bob@example.com succeeded"},
                "attributes": {"ok": True},
            },
            # Risky widening (wildcard delta 0.5 > 0.25 -> forced_re_decision)
            {
                "@timestamp": (base + timedelta(hours=25, minutes=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "resource": {"attributes": {"service.name": "auth"}},
                "body": {"text": "Audit user alpha bravo"},
                "attributes": {"ok": True},
            },
            {
                "@timestamp": (base + timedelta(hours=25, minutes=4)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "resource": {"attributes": {"service.name": "auth"}},
                "body": {"text": "Audit user charlie delta"},
                "attributes": {"ok": True},
            },
            # Singleton with secret token (only seen once -> withheld_singletons >= 1)
            {
                "@timestamp": (base + timedelta(hours=26)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "resource": {"attributes": {"service.name": "billing"}},
                "body": {"text": "Rare fatal secret sk_live_AbCdEfGh12345678"},
                "attributes": {"err": True},
            },
            # Empty body & structured body
            {
                "@timestamp": (base + timedelta(hours=27)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "resource": {"attributes": {"service.name": "checkout"}},
                "body": None,
                "attributes": {"kind": "span"},
            },
            {
                "@timestamp": (base + timedelta(hours=28)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "resource": {"attributes": {"service.name": "checkout"}},
                "body": {"event": "cart.cleared", "count": 3},
                "attributes": {"kind": "struct"},
            },
        ]
    )

    with gzip.open(data_path, "wt", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev) + "\n")

    summary = dlcr.replay_corpus(
        data_path,
        release_hours=24.0,
        warmup_hours=24.0,
        tail_fraction=0.25,
        checkpoint_every=10,
        min_support=2,
    )

    assert summary["records_total"] == len(events)
    assert summary["records_by_body_kind"] == {"text": 26, "empty": 1, "structured": 1}
    assert summary["empty_token_violations"] == 0
    assert summary["detected_pii_literals_remaining"] == 0
    assert summary["scrubbing"]["promoted_tokens"] >= 1
    assert summary["scrubbing"]["withheld_singletons"] >= 1
    assert summary["widening"]["widening_events"] >= 1
    assert summary["widening"]["forced_re_decisions"] >= 1
    # Volatile fields on the first 20 checkout events must NOT multiply fingerprints
    assert summary["services"]["checkout"] == 23
    assert summary["new_fingerprints_per_100k"][0]["unique_full_fps"] == 1
    assert summary["new_fingerprints_per_100k"][1]["unique_full_fps"] == 1
    assert summary["fingerprints_by_key_part"]["template_only"] <= 8
    # Verify NO message or template literal text leaks into summary JSON
    serialized = json.dumps(summary)
    assert "bob@example.com" not in serialized
    assert "sk_live_" not in serialized
    assert "Checkout succeeded" not in serialized
    assert "AuthLogin" not in serialized


def test_exporter_time_slices_shard_dir_and_replay_parity(tmp_path: Path):
    import decision_layer_corpus_replay as dlcr

    docs = _make_synthetic_docs()
    server = _start_mock_es(docs)
    try:
        conf = _write_conf(tmp_path, server.server_address[1])
        shard_dir = tmp_path / "otel_shards"
        meta = dlcr.export_corpus(
            deploy_conf=conf,
            index="logs-generic.otel-*",
            start_iso="2026-12-09T00:00:00Z",
            end_iso="2026-12-12T00:00:00Z",
            out_path=shard_dir,
            workers=4,
            page_size=5,
            time_slices=4,
        )
        assert meta["cluster_count"] == 45
        assert meta["exported_count"] == 45
        assert (shard_dir / "export_manifest.json").is_file()

        summary = dlcr.replay_corpus(shard_dir, checkpoint_every=20, min_support=1)
        assert summary["records_total"] == 45
        assert summary["cluster_count"] == 45
        assert summary["exported_count"] == 45
        assert summary["records_by_body_kind"] == {"text": 40, "empty": 4, "structured": 1}
        assert summary["empty_token_violations"] == 0
        assert summary["detected_pii_literals_remaining"] == 0
    finally:
        server.shutdown()


def test_committed_corpus_summary_completeness_and_privacy():
    summary_path = (
        REPO_ROOT
        / "tests"
        / "PipelineManager"
        / "data"
        / "decision_layer_corpus_summary.json"
    )
    assert summary_path.is_file()
    raw = summary_path.read_text(encoding="utf-8")
    summary = json.loads(raw)

    assert summary["cluster_count"] == summary["exported_count"] == summary["records_total"]
    assert summary["records_total"] >= 20_000_000

    by_kind = summary["records_by_body_kind"]
    assert by_kind["text"] > 0
    assert by_kind["empty"] > 0
    assert by_kind["structured"] > 0
    assert sum(by_kind.values()) == summary["records_total"]

    assert summary["empty_token_violations"] == 0
    assert summary["detected_pii_literals_remaining"] == 0
    assert summary["jruby_parity_sample"]["mismatches"] == 0
    assert summary["jruby_parity_sample"]["services_covered"] == summary["services_count"]

    # Counts and service names only — no personal paths, credentials, or log text
    for forbidden in ("/Users/", "michaelalbert", "deploy-agents.conf", "ApiKey", "sk_live_", "<*>"):
        assert forbidden not in raw


