#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Tests for pipeline_render.py: LSCL rendering, Logstash validation, 204k corpus delivery, ES holding idempotency & outage recovery, real S3+ES vault/archive/redaction, and raw_event cost."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from PipelineManager.decision_layer import bundle_compiler, contracts, pipeline_render

REPO_ROOT = Path(__file__).resolve().parents[3]
LOGSTASH_DIR = REPO_ROOT / "src" / "logstashui" / "PipelineManager" / "decision_layer" / "logstash"
SNAPSHOT_ROUTE_RB = LOGSTASH_DIR / "snapshot_route.rb"
ACTIONS_RB = LOGSTASH_DIR / "actions.rb"
LOGSTASH_IMAGE = "docker.elastic.co/logstash/logstash:9.5.2"
ES_IMAGE = "docker.elastic.co/elasticsearch/elasticsearch:9.5.4"
PYTHON_IMAGE = "docker.io/library/python:3.12-slim"


def _detect_container_runtime() -> str:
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


def _corpus_dir() -> Path:
    env = os.environ.get("DECISION_LAYER_CORPUS_DIR")
    if env:
        return Path(env)
    return Path.home() / ".local" / "share" / "logstashui-decision-layer" / "spike-002-release"


def _stage_engine(bundles_root: Path, engine_id: str) -> None:
    eng = bundles_root / "engine" / engine_id
    eng.mkdir(parents=True, exist_ok=True)
    shutil.copy2(SNAPSHOT_ROUTE_RB, eng / "snapshot_route.rb")
    shutil.copy2(ACTIONS_RB, eng / "actions.rb")
    os.chmod(bundles_root / "engine", 0o755)
    os.chmod(eng, 0o755)
    os.chmod(eng / "snapshot_route.rb", 0o644)
    os.chmod(eng / "actions.rb", 0o644)


def _make_conformance_json(compiled_files: dict[str, bytes], events: list[dict]) -> bytes:
    compiled = bundle_compiler.CompiledRelease.from_files(compiled_files)
    vectors = []
    for idx, ev in enumerate(events):
        fp = bundle_compiler.compute_fingerprint(ev, profiles=compiled.schema_profiles)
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
        row = compiled.evaluate(ev)
        vectors.append(
            {
                "id": f"v{idx}",
                "event": ev,
                "expected": {
                    "source_identity": fp.source_identity,
                    "fieldset_hash": fp.fieldset_hash,
                    "template_key": tkey,
                    "template_version": ver,
                    "fingerprint_key": fp_key,
                    "flow": row["flow"],
                },
            }
        )
    return json.dumps({"format": 1, "vectors": vectors}, sort_keys=True).encode("utf-8")


def _write_release_dir(
    bundles_root: Path,
    seq: int,
    compiled_files: dict[str, bytes],
    engine_id: str,
    sink_ids: list[str],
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


def _http_json(url: str, method: str = "GET", body: dict | None = None, timeout: float = 5.0) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        return exc.code, {"error": raw}


def _wait_es_ready(es_url: str, timeout: float = 60.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            code, payload = _http_json(f"{es_url}/_cluster/health", timeout=2.0)
            if code == 200 and payload.get("status") in ("green", "yellow"):
                return
        except Exception:
            pass
        time.sleep(0.5)
    raise AssertionError(f"Elasticsearch at {es_url} did not become ready within {timeout}s")


def _ensure_holding_template(es_url: str) -> None:
    code, body = _http_json(
        f"{es_url}/_index_template/dl-holding",
        method="PUT",
        body={
            "index_patterns": ["logs-decision_layer.holding-*"],
            "data_stream": {},
            "priority": 500,
        },
    )
    assert code == 200, f"Failed to install holding index template: {code} {body}"


def test_render_contract_security_and_escaping():
    expected_eid = hashlib.sha256(
        SNAPSHOT_ROUTE_RB.read_bytes() + b"\x00" + ACTIONS_RB.read_bytes()
    ).hexdigest()[:12]
    assert pipeline_render.compute_engine_id() == expected_eid

    # Literal credentials rejected
    for cred_field in ("password", "api_key", "cloud_auth", "user"):
        bad_reg = contracts.SinkRegistry(
            [
                contracts.SinkDefinition(
                    id="es_main",
                    kind="elasticsearch",
                    config={cred_field: "literal-secret-value"},
                )
            ]
        )
        with pytest.raises(ValueError, match="keystore"):
            pipeline_render.render_decision_pipeline(
                "stdin {}", bad_reg, "/rel", expected_eid, "main"
            )

    for cred_field in ("access_key_id", "secret_access_key"):
        bad_reg = contracts.SinkRegistry(
            [
                contracts.SinkDefinition(
                    id="s3_std",
                    kind="s3",
                    provider="s3",
                    config={cred_field: "AKIA_LITERAL"},
                )
            ]
        )
        with pytest.raises(ValueError, match="keystore"):
            pipeline_render.render_decision_pipeline(
                "stdin {}", bad_reg, "/rel", expected_eid, "main"
            )

    # metadata => true rejected
    bad_meta_reg = contracts.SinkRegistry(
        [contracts.SinkDefinition(id="es_main", kind="elasticsearch", config={"metadata": True})]
    )
    with pytest.raises(ValueError, match="metadata => true"):
        pipeline_render.render_decision_pipeline(
            "stdin {}", bad_meta_reg, "/rel", expected_eid, "main"
        )

    # Injection / newline in registry config rejected
    inj_reg = contracts.SinkRegistry(
        [contracts.SinkDefinition(id="s3_std", kind="s3", provider="s3", config={"bucket": f'a"{chr(10)}}}'})]
    )
    with pytest.raises(ValueError, match="forbidden control character"):
        pipeline_render.render_decision_pipeline(
            "stdin {}", inj_reg, "/rel", expected_eid, "main"
        )

    # Reserved gcs never renders and is excluded from sinks param; standard + vault render cleanly
    reg = contracts.SinkRegistry(
        [
            contracts.SinkDefinition(id="es_main", kind="elasticsearch"),
            contracts.SinkDefinition(id="s3_std", kind="s3", provider="s3", vault=False),
            contracts.SinkDefinition(id="s3_vault", kind="s3", provider="s3", vault=True),
            contracts.SinkDefinition(
                id="gcs_future", kind="s3", provider="gcs", allow_reserved_gcs=True
            ),
        ]
    )
    lscl = pipeline_render.render_decision_pipeline(
        "stdin {}", reg, "/rel", expected_eid, "main"
    )
    assert "gcs_future" not in lscl
    assert 'sinks" => "es_main,s3_std,s3_vault"' in lscl
    assert "metadata => true" not in lscl
    assert "${ES_MAIN_USER}" in lscl
    assert "${ES_MAIN_PASSWORD}" in lscl
    assert "${S3_STD_ACCESS_KEY_ID}" in lscl
    assert "${S3_VAULT_SECRET_ACCESS_KEY}" in lscl
    assert "if [@metadata][d][out][es_main] and ![@metadata][archive_only]" in lscl
    assert "if [@metadata][d][out][s3_vault] and [@metadata][raw_event]" in lscl
    assert 'codec => line { format => "%{[@metadata][raw_event]}" }' in lscl
    assert 'document_id => "%{[@metadata][holding_doc_id]}"' in lscl
    assert "decision_layer_unrouted" in lscl
    # Backstop block must NOT have document_id
    backstop_idx = lscl.index('id => "decision_layer_out_backstop"')
    assert "document_id" not in lscl[backstop_idx:]


def test_render_logstash_config_test_and_exit_and_backstop():
    rt = _detect_container_runtime()
    eid = pipeline_render.compute_engine_id()
    reg = contracts.SinkRegistry(
        [
            contracts.SinkDefinition(id="es_main", kind="elasticsearch"),
            contracts.SinkDefinition(id="s3_std", kind="s3", provider="s3", vault=False),
            contracts.SinkDefinition(id="s3_vault", kind="s3", provider="s3", vault=True),
        ]
    )
    work = Path(tempfile.mkdtemp(prefix="dl_cfgtest_"))
    os.chmod(work, 0o777)
    try:
        rel_dir = work / "rel"
        rel_dir.mkdir()
        os.chmod(rel_dir, 0o777)
        _stage_engine(rel_dir, eid)
        (rel_dir / "status").mkdir()
        os.chmod(rel_dir / "status", 0o777)

        conf_dir = work / "conf"
        conf_dir.mkdir()
        os.chmod(conf_dir, 0o755)
        out_dir = work / "out"
        out_dir.mkdir()
        os.chmod(out_dir, 0o777)

        lscl = pipeline_render.render_decision_pipeline(
            "stdin {}", reg, "/rel", eid, "main"
        )
        (conf_dir / "real.conf").write_text(lscl, encoding="utf-8")

        proc = subprocess.run(
            [
                rt,
                "run",
                "--rm",
                "-e",
                "LS_JAVA_OPTS=-Xms1g -Xmx1g",
                "-e",
                "XPACK_MONITORING_ENABLED=false",
                "-e",
                "ES_MAIN_USER=u",
                "-e",
                "ES_MAIN_PASSWORD=p",
                "-e",
                "S3_STD_ACCESS_KEY_ID=ak",
                "-e",
                "S3_STD_SECRET_ACCESS_KEY=sk",
                "-e",
                "S3_VAULT_ACCESS_KEY_ID=ak",
                "-e",
                "S3_VAULT_SECRET_ACCESS_KEY=sk",
                "-e",
                "HOLDING_ES_USER=u",
                "-e",
                "HOLDING_ES_PASSWORD=p",
                "-v",
                f"{rel_dir}:/rel:ro",
                "-v",
                f"{conf_dir}:/conf:ro",
                LOGSTASH_IMAGE,
                "-f",
                "/conf/real.conf",
                "--config.test_and_exit",
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "Config Validation Result: OK" in proc.stdout + proc.stderr

        # Also prove the unrouted backstop catches an event naming a non-existent sink without document_id
        lscl_backstop = pipeline_render.render_decision_pipeline(
            """generator { count => 1 lines => ['{"message":"unrouted probe"}'] codec => json }""",
            reg,
            "/rel",
            eid,
            "main",
            output_overrides={
                "es_main": {"type": "file", "path": "/out/es_main.ndjson"},
                "s3_std": {"type": "file", "path": "/out/s3_std.ndjson"},
                "s3_vault": {"type": "file", "path": "/out/s3_vault.ndjson"},
                "holding": {"type": "file", "path": "/out/holding.ndjson"},
                "backstop": {"type": "file", "path": "/out/backstop.ndjson"},
            },
        )
        # Inject an unrouted row metadata right after snapshot_route so backstop branch is exercised
        injected = lscl_backstop.replace(
            "  if [@metadata][d][shadow] {",
            "  ruby { code => 'event.set(\"[@metadata][d]\", {\"flow\" => \"weird\", \"out\" => {\"nonexistent_sink\" => \"idx\"}, \"redact\" => [], \"sample_permille\" => 1000, \"drop\" => false, \"shadow\" => false})' }\n  if [@metadata][d][shadow] {",
        )
        (conf_dir / "backstop.conf").write_text(injected, encoding="utf-8")
        proc2 = subprocess.run(
            [
                rt,
                "run",
                "--rm",
                "-e",
                "LS_JAVA_OPTS=-Xms1g -Xmx1g",
                "-e",
                "XPACK_MONITORING_ENABLED=false",
                "-v",
                f"{rel_dir}:/rel",
                "-v",
                f"{conf_dir}:/conf:ro",
                "-v",
                f"{out_dir}:/out",
                LOGSTASH_IMAGE,
                "-f",
                "/conf/backstop.conf",
                "--pipeline.workers",
                "1",
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert proc2.returncode == 0, proc2.stdout + proc2.stderr
        bs_lines = [
            json.loads(line)
            for line in (out_dir / "backstop.ndjson").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len(bs_lines) == 1
        assert "decision_layer_unrouted" in bs_lines[0].get("tags", [])
        assert not (out_dir / "holding.ndjson").exists()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_render_204k_corpus_all_eight_spike004_actions():
    corpus = _corpus_dir()
    assert (corpus / "ref.ndjson").is_file(), f"Missing frozen corpus at {corpus}"
    rt = _detect_container_runtime()
    eid = pipeline_render.compute_engine_id()

    registry = contracts.SinkRegistry(
        [
            contracts.SinkDefinition(id="es_main", kind="elasticsearch"),
            contracts.SinkDefinition(id="s3_std", kind="s3", provider="s3", vault=False),
        ]
    )

    templates = json.loads((corpus / "templates.json").read_text(encoding="utf-8"))
    tree = json.loads((corpus / "tree.json").read_text(encoding="utf-8"))
    masks = json.loads((corpus / "masks.json").read_text(encoding="utf-8"))
    reference_ids = json.loads((corpus / "reference.json").read_text(encoding="utf-8"))

    # All 8 spike-004 actions (D-17): ops, access, cold, restricted, debug, noise, shadow_drop, holding
    spike_flows = [
        contracts.FlowDefinition(flow="ops", precedence=10, out={"es_main": "logs-ops"}),
        contracts.FlowDefinition(
            flow="access", precedence=20, out={"es_main": "logs-access", "s3_std": "access"}
        ),
        contracts.FlowDefinition(flow="cold", precedence=30, out={"s3_std": "cold"}),
        contracts.FlowDefinition(
            flow="restricted",
            precedence=40,
            out={"es_main": "logs-restricted"},
            redact=["[attributes][user][email]"],
        ),
        contracts.FlowDefinition(
            flow="debug", precedence=50, out={"es_main": "logs-debug"}, sample_permille=100
        ),
        contracts.FlowDefinition(flow="noise", precedence=60, out={}, drop=True),
        contracts.FlowDefinition(
            flow="shadow_drop",
            precedence=70,
            out={"es_main": "logs-shadow"},
            drop=True,
            shadow=True,
        ),
    ]
    flow_names = [f.flow for f in spike_flows]

    # Sample envelope matches what Logstash file input produces at /data/ref.ndjson
    sample_ev = {
        "message": "x",
        "seq_idx": 0,
        "attributes": {"user": {"email": "u@example.com"}},
        "event": {"original": "raw"},
        "log": {"file": {"path": "/data/ref.ndjson"}},
    }
    fp_base = bundle_compiler.compute_fingerprint(sample_ev)

    seq = 1
    bindings = []
    expected_flow_by_tid: dict[int, str] = {}
    for t in templates:
        tid = int(t["id"])
        if (tid + seq) % 13 == 0:
            expected_flow_by_tid[tid] = "holding"
            continue
        fname = flow_names[(tid + seq) % 7]
        expected_flow_by_tid[tid] = fname
        bindings.append(
            bundle_compiler.BindingSpec(
                fingerprint_key=bundle_compiler.format_fingerprint_key(
                    fp_base.source_identity, fp_base.fieldset_hash, f"t{tid}", 1
                ),
                flow=fname,
            )
        )

    rel_input = bundle_compiler.ReleaseInput(
        flows=spike_flows,
        bindings=bindings,
        sink_registry=registry,
        templates=templates,
        tree=tree,
        masks=masks,
        min_support=1,
    )
    compiled = bundle_compiler.compile_release(rel_input)

    work = Path(tempfile.mkdtemp(prefix="dl_204k_render_"))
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
        _stage_engine(rel_dir, eid)

        # Build prepared 204,000-line corpus with seq_idx, planted PII, and event.original
        raw_lines = (corpus / "ref.ndjson").read_text(encoding="utf-8").splitlines()
        assert len(raw_lines) == 204_000
        assert len(reference_ids) == 204_000
        with (data_dir / "ref.ndjson").open("w", encoding="utf-8") as fout:
            for idx, line in enumerate(raw_lines):
                obj = json.loads(line)
                obj["seq_idx"] = idx
                obj["attributes"] = {"user": {"email": f"user-{idx}@example.com"}}
                obj["event"] = {"original": f"orig-secret-{idx}"}
                fout.write(json.dumps(obj, ensure_ascii=False) + "\n")

        # Synthetic conformance vectors (not from corpus)
        synth_ev = {
            "message": "Synthetic probe order 123",
            "seq_idx": -1,
            "attributes": {"user": {"email": "synth@example.com"}},
            "event": {"original": "synth"},
            "log": {"file": {"path": "/data/ref.ndjson"}},
        }
        conf_bytes = _make_conformance_json(compiled, [synth_ev])
        rel_name = _write_release_dir(
            rel_dir, seq, compiled, eid, ["es_main", "s3_std"], conf_bytes
        )
        _swap_current(rel_dir, rel_name)

        input_lscl = """
input {
  file {
    path => "/data/ref.ndjson"
    mode => "read"
    sincedb_path => "/dev/null"
    codec => json
    file_completed_action => "log"
    file_completed_log_path => "/tmp/done_204k.log"
    exit_after_read => true
  }
}
"""
        lscl = pipeline_render.render_decision_pipeline(
            input_lscl,
            registry,
            "/rel",
            eid,
            "main",
            output_overrides={
                "es_main": {"type": "file", "path": "/out/es_main.ndjson"},
                "s3_std": {"type": "file", "path": "/out/s3_std.ndjson"},
                "holding": {"type": "file", "path": "/out/holding.ndjson"},
                "backstop": {"type": "file", "path": "/out/backstop.ndjson"},
            },
        )
        # Expose index/prefix metadata fields in file outputs for oracle assertion
        lscl = lscl.replace(
            "  if [@metadata][d][shadow] {",
            "  ruby { code => 'd = event.get(\"[@metadata][d]\"); event.set(\"_dl_flow\", d[\"flow\"]); event.set(\"_dl_out\", d[\"out\"])' }\n  if [@metadata][d][shadow] {",
        )
        (conf_dir / "pipeline.conf").write_text(lscl, encoding="utf-8")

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
                "/conf/pipeline.conf",
                "--pipeline.workers",
                "4",
                "--pipeline.batch.size",
                "250",
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert not (out_dir / "backstop.ndjson").exists(), "Backstop received unexpected events"

        expected_counts = {name: 0 for name in flow_names + ["holding"]}
        for ref_id in reference_ids:
            fname = "holding" if ref_id is None else expected_flow_by_tid[int(ref_id)]
            expected_counts[fname] += 1

        es_seen: dict[int, dict] = {}
        for line in (out_dir / "es_main.ndjson").read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            doc = json.loads(line)
            es_seen[int(doc["seq_idx"])] = doc

        s3_seen: dict[int, dict] = {}
        for line in (out_dir / "s3_std.ndjson").read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            doc = json.loads(line)
            s3_seen[int(doc["seq_idx"])] = doc

        holding_seen: dict[int, dict] = {}
        for line in (out_dir / "holding.ndjson").read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            doc = json.loads(line)
            holding_seen[int(doc["seq_idx"])] = doc

        debug_total = 0
        debug_kept = 0
        for idx, ref_id in enumerate(reference_ids):
            exp = "holding" if ref_id is None else expected_flow_by_tid[int(ref_id)]
            if exp == "ops":
                doc = es_seen[idx]
                assert doc["_dl_out"]["es_main"] == "logs-ops"
                assert idx not in s3_seen and idx not in holding_seen
            elif exp == "access":
                assert es_seen[idx]["_dl_out"]["es_main"] == "logs-access"
                assert s3_seen[idx]["_dl_out"]["s3_std"] == "access"
                assert idx not in holding_seen
            elif exp == "cold":
                assert s3_seen[idx]["_dl_out"]["s3_std"] == "cold"
                assert idx not in es_seen and idx not in holding_seen
            elif exp == "restricted":
                doc = es_seen[idx]
                assert doc["_dl_out"]["es_main"] == "logs-restricted"
                assert "email" not in doc.get("attributes", {}).get("user", {})
                assert "original" not in doc.get("event", {})
                assert idx not in s3_seen and idx not in holding_seen
            elif exp == "debug":
                debug_total += 1
                if idx in es_seen:
                    debug_kept += 1
                    assert es_seen[idx]["_dl_out"]["es_main"] == "logs-debug"
                assert idx not in s3_seen and idx not in holding_seen
            elif exp == "noise":
                assert idx not in es_seen and idx not in s3_seen and idx not in holding_seen
            elif exp == "shadow_drop":
                doc = es_seen[idx]
                assert doc["_dl_out"]["es_main"] == "logs-shadow"
                assert "would_apply" in doc.get("tags", [])
                assert idx not in s3_seen and idx not in holding_seen
            elif exp == "holding":
                doc = holding_seen[idx]
                dl = doc["decision_layer"]
                assert dl["source_identity"] == "unknown"
                assert dl["fieldset_hash"]
                assert dl["template_key"] == ("t_pending" if ref_id is None else f"t{ref_id}")
                assert dl["release_seq"] == seq
                assert idx not in es_seen and idx not in s3_seen

        assert debug_total > 1000
        rate = debug_kept / debug_total
        assert 0.085 <= rate <= 0.115, f"debug sampling rate out of range: {rate:.4f}"
        assert len(holding_seen) == expected_counts["holding"]
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_real_elasticsearch_holding_idempotency_and_outage_recovery():
    rt = _detect_container_runtime()
    eid = pipeline_render.compute_engine_id()
    registry = contracts.SinkRegistry(
        [
            contracts.SinkDefinition(
                id="es_main",
                kind="elasticsearch",
                config={"hosts": ["http://es:9200"], "auth_mode": "none", "ssl_enabled": False},
            )
        ]
    )

    net_name = f"dl_es_net_{os.getpid()}"
    es_name = f"dl_es_{os.getpid()}"
    proxy_name = f"dl_proxy_{os.getpid()}"
    ls_name = f"dl_ls_es_{os.getpid()}"

    work = Path(tempfile.mkdtemp(prefix="dl_es_hold_"))
    os.chmod(work, 0o777)
    proxy_port = 19215
    es_host_port = 19214
    try:
        subprocess.run([rt, "network", "create", net_name], check=True, capture_output=True)
        subprocess.run(
            [
                rt,
                "run",
                "-d",
                "--name",
                es_name,
                "--network",
                net_name,
                "--network-alias",
                "es",
                "-p",
                f"{es_host_port}:9200",
                "-e",
                "discovery.type=single-node",
                "-e",
                "xpack.security.enabled=false",
                "-e",
                "ES_JAVA_OPTS=-Xms512m -Xmx512m",
                ES_IMAGE,
            ],
            check=True,
            capture_output=True,
        )
        es_url = f"http://127.0.0.1:{es_host_port}"
        _wait_es_ready(es_url, timeout=90.0)
        _ensure_holding_template(es_url)

        # Fault-injecting HTTP proxy in front of ES:
        # Normal requests forward cleanly; when /_admin/arm_outage is POSTed, the NEXT /_bulk
        # request IS forwarded to ES (indexing the batch!) and then returns 503 to Logstash,
        # followed by a 2-second 503 outage window before recovering. This proves BOTH outage
        # survival and idempotent duplicate-batch retry via action=>"create" + holding_doc_id.
        proxy_script = """
import http.server, json, os, threading, time, urllib.request, urllib.error

UPSTREAM = "http://es:9200"
LOCK = threading.Lock()
STATE = {"inject_next_bulk": False, "outage_until": 0.0, "injected_bulks": 0}

class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, fmt, *args):
        pass
    def _read_body(self):
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            buf = bytearray()
            while True:
                line = self.rfile.readline()
                if not line:
                    break
                size = int(line.strip().split(b";", 1)[0], 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\\r\\n", b""):
                        pass
                    break
                buf.extend(self.rfile.read(size))
                self.rfile.read(2)
            return bytes(buf)
        cl = int(self.headers.get("Content-Length", "0"))
        return self.rfile.read(cl) if cl > 0 else b""
    def _send(self, code, headers, body):
        self.send_response(code)
        for k, v in headers:
            if k.lower() in ("content-length", "transfer-encoding", "connection"):
                continue
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if body:
            self.wfile.write(body)
        self.close_connection = True
    def do_any(self):
        body = self._read_body()
        if self.path == "/_admin/arm_outage":
            with LOCK:
                STATE["inject_next_bulk"] = True
                STATE["outage_until"] = 0.0
                STATE["injected_bulks"] = 0
            self._send(200, [("Content-Type", "application/json")], b'{"armed":true}')
            return
        if self.path == "/_admin/stats":
            with LOCK:
                out = json.dumps(STATE).encode("utf-8")
            self._send(200, [("Content-Type", "application/json")], out)
            return

        drop_after_forward = False
        now = time.time()
        with LOCK:
            if now < STATE["outage_until"]:
                self._send(503, [("Content-Type", "application/json")], b'{"error":"simulated outage"}')
                return
            if self.path.startswith("/_bulk") and STATE["inject_next_bulk"]:
                STATE["inject_next_bulk"] = False
                STATE["outage_until"] = now + 2.0
                STATE["injected_bulks"] += 1
                drop_after_forward = True

        fwd_headers = {
            k: v
            for k, v in self.headers.items()
            if k.lower() not in ("host", "content-length", "transfer-encoding", "connection")
        }
        if body:
            fwd_headers["Content-Length"] = str(len(body))
        req = urllib.request.Request(UPSTREAM + self.path, data=body if body else None, headers=fwd_headers, method=self.command)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                resp_body = resp.read()
                resp_headers = list(resp.getheaders())
                code = resp.status
        except urllib.error.HTTPError as e:
            resp_body = e.read()
            resp_headers = list(e.headers.items())
            code = e.code

        if drop_after_forward:
            self._send(503, [("Content-Type", "application/json")], b'{"error":"post-commit outage"}')
            return
        self._send(code, resp_headers, resp_body)

    do_GET = do_any
    do_POST = do_any
    do_PUT = do_any
    do_HEAD = do_any
    do_DELETE = do_any

http.server.ThreadingHTTPServer(("0.0.0.0", 9200), Handler).serve_forever()
"""
        proxy_dir = work / "proxy"
        proxy_dir.mkdir()
        (proxy_dir / "proxy.py").write_text(proxy_script, encoding="utf-8")
        os.chmod(proxy_dir, 0o755)
        os.chmod(proxy_dir / "proxy.py", 0o644)

        subprocess.run(
            [
                rt,
                "run",
                "-d",
                "--name",
                proxy_name,
                "--network",
                net_name,
                "--network-alias",
                "esproxy",
                "-p",
                f"{proxy_port}:9200",
                "-v",
                f"{proxy_dir}:/app:ro",
                PYTHON_IMAGE,
                "python",
                "/app/proxy.py",
            ],
            check=True,
            capture_output=True,
        )
        proxy_url = f"http://127.0.0.1:{proxy_port}"
        _wait_es_ready(proxy_url, timeout=30.0)

        rel_dir = work / "rel"
        conf_dir = work / "conf"
        for d in (rel_dir, conf_dir):
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o777)
        (rel_dir / "status").mkdir()
        os.chmod(rel_dir / "status", 0o777)
        _stage_engine(rel_dir, eid)

        # Build minimal release so misses go to holding
        miner = bundle_compiler.DrainMiner(masking_enabled=True)
        miner.add_log_message("known line 1")
        compiled = bundle_compiler.compile_release(
            bundle_compiler.ReleaseInput(
                flows=[contracts.FlowDefinition(flow="ops", precedence=10, out={"es_main": "logs-ops"})],
                bindings=[],
                sink_registry=registry,
                drain_miner=miner,
                min_support=1,
            )
        )
        rel_name = _write_release_dir(
            rel_dir, 1, compiled, eid, ["es_main"], _make_conformance_json(compiled, [{"message": "known line 1"}])
        )
        _swap_current(rel_dir, rel_name)

        input_lscl = """
input {
  generator {
    count => 1000
    lines => ['{"resource":{"attributes":{"service.name":"hold-svc"}},"message":"identical positionless miss"}']
    codec => json
  }
}
"""
        lscl = pipeline_render.render_decision_pipeline(
            input_lscl,
            registry,
            "/rel",
            eid,
            "main",
            holding_config={
                "hosts": ["http://esproxy:9200"],
                "auth_mode": "none",
                "ssl_enabled": False,
            },
        )
        (conf_dir / "holding.conf").write_text(lscl, encoding="utf-8")

        # Part A: Clean run -> 1,000 identical position-less lines produce 1,000 docs with decision_layer fields
        proc_a = subprocess.run(
            [
                rt,
                "run",
                "--rm",
                "--network",
                net_name,
                "-e",
                "LS_JAVA_OPTS=-Xms1g -Xmx1g",
                "-e",
                "XPACK_MONITORING_ENABLED=false",
                "-e",
                "ES_MAIN_USER=u",
                "-e",
                "ES_MAIN_PASSWORD=p",
                "-v",
                f"{rel_dir}:/rel",
                "-v",
                f"{conf_dir}:/conf:ro",
                LOGSTASH_IMAGE,
                "-f",
                "/conf/holding.conf",
                "--pipeline.workers",
                "2",
                "--pipeline.batch.size",
                "100",
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert proc_a.returncode == 0, proc_a.stdout + proc_a.stderr
        _http_json(f"{es_url}/logs-decision_layer.holding-default/_refresh", method="POST")
        c_code, c_body = _http_json(f"{es_url}/logs-decision_layer.holding-default/_count")
        assert c_code == 200 and c_body["count"] == 1000, f"Expected 1000 holding docs, got {c_body}"

        s_code, s_body = _http_json(
            f"{es_url}/logs-decision_layer.holding-default/_search",
            method="POST",
            body={"size": 1000, "_source": ["decision_layer", "message"]},
        )
        assert s_code == 200
        hits = s_body["hits"]["hits"]
        assert len(hits) == 1000
        for h in hits:
            dl = h["_source"]["decision_layer"]
            assert dl["source_identity"] == "hold-svc"
            assert dl["fieldset_hash"]
            assert dl["template_key"] == "t_pending"
            assert dl["release_seq"] == 1

        # Part B: Clear data stream, arm proxy outage + post-commit retry, re-run 1,000 events
        d_code, d_body = _http_json(
            f"{es_url}/_data_stream/logs-decision_layer.holding-default", method="DELETE"
        )
        assert d_code == 200, d_body
        _http_json(f"{proxy_url}/_admin/arm_outage", method="POST")

        proc_b = subprocess.run(
            [
                rt,
                "run",
                "--rm",
                "--name",
                ls_name,
                "--network",
                net_name,
                "-e",
                "LS_JAVA_OPTS=-Xms1g -Xmx1g",
                "-e",
                "XPACK_MONITORING_ENABLED=false",
                "-e",
                "ES_MAIN_USER=u",
                "-e",
                "ES_MAIN_PASSWORD=p",
                "-v",
                f"{rel_dir}:/rel",
                "-v",
                f"{conf_dir}:/conf:ro",
                LOGSTASH_IMAGE,
                "-f",
                "/conf/holding.conf",
                "--pipeline.workers",
                "1",
                "--pipeline.batch.size",
                "100",
            ],
            capture_output=True,
            text=True,
            timeout=150,
        )
        assert proc_b.returncode == 0, proc_b.stdout + proc_b.stderr
        _, pstats = _http_json(f"{proxy_url}/_admin/stats")
        assert pstats["injected_bulks"] == 1, f"Outage injection did not trigger: {pstats}"

        _http_json(f"{es_url}/logs-decision_layer.holding-default/_refresh", method="POST")
        c2_code, c2_body = _http_json(f"{es_url}/logs-decision_layer.holding-default/_count")
        assert c2_code == 200 and c2_body["count"] == 1000, (
            f"Expected exact 1000 docs after outage + duplicate retry, got {c2_body}"
        )
    finally:
        for cname in (ls_name, proxy_name, es_name):
            subprocess.run([rt, "rm", "-f", cname], capture_output=True)
        subprocess.run([rt, "network", "rm", net_name], capture_output=True)
        shutil.rmtree(work, ignore_errors=True)


def test_real_s3_and_es_vault_redacted_sample_and_raw_event_cost():
    rt = _detect_container_runtime()
    eid = pipeline_render.compute_engine_id()

    net_name = f"dl_s3_net_{os.getpid()}"
    es_name = f"dl_s3_es_{os.getpid()}"
    s3_name = f"dl_s3_srv_{os.getpid()}"
    work = Path(tempfile.mkdtemp(prefix="dl_s3_real_"))
    os.chmod(work, 0o777)
    es_port = 19224
    s3_port = 19000

    try:
        subprocess.run([rt, "network", "create", net_name], check=True, capture_output=True)
        subprocess.run(
            [
                rt,
                "run",
                "-d",
                "--name",
                es_name,
                "--network",
                net_name,
                "--network-alias",
                "es",
                "-p",
                f"{es_port}:9200",
                "-e",
                "discovery.type=single-node",
                "-e",
                "xpack.security.enabled=false",
                "-e",
                "ES_JAVA_OPTS=-Xms512m -Xmx512m",
                ES_IMAGE,
            ],
            check=True,
            capture_output=True,
        )

        # Lightweight S3-compatible HTTP container (supports path-style PUT/GET/HEAD/DELETE & aws-chunked)
        s3_server_script = """
import hashlib, http.server, os
from pathlib import Path

STORE = Path("/s3data")
STORE.mkdir(parents=True, exist_ok=True)

def _decode_aws_chunked(raw: bytes) -> bytes:
    out = bytearray()
    pos = 0
    n = len(raw)
    while pos < n:
        crlf = raw.find(b"\\r\\n", pos)
        if crlf < 0:
            break
        header = raw[pos:crlf].decode("ascii", errors="replace")
        size_hex = header.split(";", 1)[0].strip()
        if not size_hex:
            pos = crlf + 2
            continue
        size = int(size_hex, 16)
        pos = crlf + 2
        if size == 0:
            break
        out.extend(raw[pos:pos + size])
        pos += size + 2
    return bytes(out)

class S3Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, fmt, *args):
        pass
    def _obj_path(self):
        rel = self.path.split("?", 1)[0].lstrip("/")
        target = (STORE / rel).resolve()
        if not str(target).startswith(str(STORE.resolve())):
            raise ValueError("path traversal")
        return target
    def _read_payload(self):
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            buf = bytearray()
            while True:
                line = self.rfile.readline()
                if not line:
                    break
                size = int(line.strip().split(b";", 1)[0], 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\\r\\n", b""):
                        pass
                    break
                buf.extend(self.rfile.read(size))
                self.rfile.read(2)
            raw = bytes(buf)
        else:
            cl = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(cl) if cl > 0 else b""
        if "STREAMING-AWS4-HMAC-SHA256-PAYLOAD" in (self.headers.get("x-amz-content-sha256") or ""):
            return _decode_aws_chunked(raw)
        return raw
    def do_HEAD(self):
        p = self._obj_path()
        if self.path.count("/") <= 1 or p.is_dir():
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if p.is_file():
            self.send_response(200)
            self.send_header("Content-Length", str(p.stat().st_size))
            self.end_headers()
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
    def do_GET(self):
        p = self._obj_path()
        if p.is_file():
            data = p.read_bytes()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            xml = b'<?xml version="1.0" encoding="UTF-8"?><ListBucketResult><Name>bucket</Name><IsTruncated>false</IsTruncated></ListBucketResult>'
            self.send_response(200)
            self.send_header("Content-Type", "application/xml")
            self.send_header("Content-Length", str(len(xml)))
            self.end_headers()
            self.wfile.write(xml)
    def do_PUT(self):
        p = self._obj_path()
        data = self._read_payload()
        if self.path.count("/") <= 1 and not data:
            p.mkdir(parents=True, exist_ok=True)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        etag = hashlib.md5(data).hexdigest()
        self.send_response(200)
        self.send_header("ETag", f'"{etag}"')
        self.send_header("Content-Length", "0")
        self.end_headers()
    def do_DELETE(self):
        p = self._obj_path()
        if p.is_file():
            p.unlink()
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

http.server.ThreadingHTTPServer(("0.0.0.0", 9000), S3Handler).serve_forever()
"""
        s3_app = work / "s3_app"
        s3_data = work / "s3_data"
        s3_app.mkdir()
        s3_data.mkdir()
        os.chmod(s3_app, 0o755)
        os.chmod(s3_data, 0o777)
        (s3_app / "s3_srv.py").write_text(s3_server_script, encoding="utf-8")
        os.chmod(s3_app / "s3_srv.py", 0o644)

        subprocess.run(
            [
                rt,
                "run",
                "-d",
                "--name",
                s3_name,
                "--network",
                net_name,
                "--network-alias",
                "s3srv",
                "-p",
                f"{s3_port}:9000",
                "-v",
                f"{s3_app}:/app:ro",
                "-v",
                f"{s3_data}:/s3data",
                PYTHON_IMAGE,
                "python",
                "/app/s3_srv.py",
            ],
            check=True,
            capture_output=True,
        )

        es_url = f"http://127.0.0.1:{es_port}"
        _wait_es_ready(es_url, timeout=90.0)
        _ensure_holding_template(es_url)

        registry = contracts.SinkRegistry(
            [
                contracts.SinkDefinition(
                    id="es_main",
                    kind="elasticsearch",
                    config={"hosts": ["http://es:9200"], "auth_mode": "none", "ssl_enabled": False},
                ),
                contracts.SinkDefinition(
                    id="s3_std",
                    kind="s3",
                    provider="s3",
                    vault=False,
                    config={
                        "bucket": "std-bucket",
                        "region": "us-east-1",
                        "endpoint": "http://s3srv:9000",
                        "additional_settings": {"force_path_style": True},
                        "validate_credentials_on_root_bucket": False,
                        "restore": False,
                    },
                ),
                contracts.SinkDefinition(
                    id="s3_vault",
                    kind="s3",
                    provider="s3",
                    vault=True,
                    config={
                        "bucket": "vault-bucket",
                        "region": "us-east-1",
                        "endpoint": "http://s3srv:9000",
                        "additional_settings": {"force_path_style": True},
                        "validate_credentials_on_root_bucket": False,
                        "restore": False,
                    },
                ),
            ]
        )

        miner = bundle_compiler.DrainMiner(masking_enabled=True)
        miner.add_log_message("Payment 101 processed")
        miner.add_log_message("Payment 102 processed")
        tid = f"t{miner.match('Payment 101 processed').cluster_id}"

        sample_ev = {
            "resource": {"attributes": {"service.name": "payments"}},
            "body": {"text": "Payment 101 processed"},
            "attributes": {"user": {"email": "a@b.c"}, "card": "4111"},
            "event": {"original": "raw"},
            "seq_idx": 0,
            "log": {"file": {"path": "/data/pay.ndjson"}},
        }
        fp = bundle_compiler.compute_fingerprint(sample_ev)
        fp_key = bundle_compiler.format_fingerprint_key(
            fp.source_identity, fp.fieldset_hash, tid, 1
        )
        compiled = bundle_compiler.compile_release(
            bundle_compiler.ReleaseInput(
                flows=[
                    contracts.FlowDefinition(
                        flow="vault_redact_sample",
                        precedence=10,
                        out={"s3_vault": "vault/", "s3_std": "std/", "es_main": "logs-pay"},
                        archive_payload_mode="raw_vault",
                        trust_tier="high",
                        human_approval_id="APR-S3-1",
                        redact=["[attributes][user][email]", "[attributes][card]"],
                        sample_permille=100,
                    )
                ],
                bindings=[bundle_compiler.BindingSpec(fingerprint_key=fp_key, flow="vault_redact_sample")],
                sink_registry=registry,
                drain_miner=miner,
                min_support=1,
            )
        )

        rel_dir = work / "rel"
        data_dir = work / "data"
        conf_dir = work / "conf"
        for d in (rel_dir, data_dir, conf_dir):
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o777)
        (rel_dir / "status").mkdir()
        os.chmod(rel_dir / "status", 0o777)
        _stage_engine(rel_dir, eid)

        events = [
            {
                "resource": {"attributes": {"service.name": "payments"}},
                "body": {"text": f"Payment {1000 + i} processed"},
                "attributes": {
                    "user": {"email": f"secret-user-{i}@pci.example"},
                    "card": f"4111-SECRET-CARD-{i:04d}",
                },
                "event": {"original": f"secret-user-{i}@pci.example 4111-SECRET-CARD-{i:04d}"},
                "seq_idx": i,
            }
            for i in range(200)
        ]
        (data_dir / "pay.ndjson").write_text(
            "\n".join(json.dumps(ev) for ev in events) + "\n", encoding="utf-8"
        )

        rel_name = _write_release_dir(
            rel_dir,
            1,
            compiled,
            eid,
            ["es_main", "s3_std", "s3_vault"],
            _make_conformance_json(compiled, [sample_ev]),
        )
        _swap_current(rel_dir, rel_name)

        input_lscl = """
input {
  file {
    path => "/data/pay.ndjson"
    mode => "read"
    sincedb_path => "/dev/null"
    codec => json
    file_completed_action => "log"
    file_completed_log_path => "/tmp/done_s3.log"
    exit_after_read => true
  }
}
"""
        lscl = pipeline_render.render_decision_pipeline(
            input_lscl,
            registry,
            "/rel",
            eid,
            "main",
            holding_config={
                "hosts": ["http://es:9200"],
                "auth_mode": "none",
                "ssl_enabled": False,
            },
        )
        (conf_dir / "s3_es.conf").write_text(lscl, encoding="utf-8")

        proc = subprocess.run(
            [
                rt,
                "run",
                "--rm",
                "--network",
                net_name,
                "-e",
                "LS_JAVA_OPTS=-Xms1g -Xmx1g",
                "-e",
                "XPACK_MONITORING_ENABLED=false",
                "-e",
                "S3_STD_ACCESS_KEY_ID=testak",
                "-e",
                "S3_STD_SECRET_ACCESS_KEY=testsk",
                "-e",
                "S3_VAULT_ACCESS_KEY_ID=testak",
                "-e",
                "S3_VAULT_SECRET_ACCESS_KEY=testsk",
                "-v",
                f"{rel_dir}:/rel",
                "-v",
                f"{data_dir}:/data:ro",
                "-v",
                f"{conf_dir}:/conf:ro",
                LOGSTASH_IMAGE,
                "-f",
                "/conf/s3_es.conf",
                "--pipeline.workers",
                "2",
            ],
            capture_output=True,
            text=True,
            timeout=150,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr

        # Verify vault bucket: all 200 raw events preserved verbatim
        vault_files = list((s3_data / "vault-bucket").rglob("*"))
        vault_docs = []
        for vf in vault_files:
            if vf.is_file():
                for line in vf.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        vault_docs.append(json.loads(line))
        assert len(vault_docs) == 200, f"Expected 200 vault docs, got {len(vault_docs)}"
        by_idx_vault = {int(d["seq_idx"]): d for d in vault_docs}
        for i in range(200):
            vd = by_idx_vault[i]
            assert vd["attributes"]["user"]["email"] == f"secret-user-{i}@pci.example"
            assert vd["attributes"]["card"] == f"4111-SECRET-CARD-{i:04d}"
            assert f"4111-SECRET-CARD-{i:04d}" in vd["event"]["original"]

        # Verify standard S3 archive: all 200 events delivered (not sampled out!), zero secrets leaked
        std_files = list((s3_data / "std-bucket").rglob("*"))
        std_docs = []
        for sf in std_files:
            if sf.is_file():
                raw_text = sf.read_text(encoding="utf-8")
                assert "SECRET-CARD" not in raw_text
                assert "pci.example" not in raw_text
                for line in raw_text.splitlines():
                    if line.strip():
                        std_docs.append(json.loads(line))
        assert len(std_docs) == 200, f"Expected 200 std archive docs, got {len(std_docs)}"
        for sd in std_docs:
            assert "email" not in sd.get("attributes", {}).get("user", {})
            assert "card" not in sd.get("attributes", {})
            assert "original" not in sd.get("event", {})

        # Verify ES index: sampled (~10% of 200), zero secrets leaked
        _http_json(f"{es_url}/logs-pay/_refresh", method="POST")
        es_code, es_body = _http_json(
            f"{es_url}/logs-pay/_search", method="POST", body={"size": 200}
        )
        assert es_code == 200, es_body
        es_hits = es_body["hits"]["hits"]
        assert 5 <= len(es_hits) <= 40, f"Expected ~10% sample in ES, got {len(es_hits)}"
        es_raw = json.dumps(es_hits)
        assert "SECRET-CARD" not in es_raw
        assert "pci.example" not in es_raw
        for h in es_hits:
            src = h["_source"]
            assert "email" not in src.get("attributes", {}).get("user", {})
            assert "card" not in src.get("attributes", {})
            assert "original" not in src.get("event", {})

        # Measure extra cost of raw_event (event.to_json) in actions.rb over 50,000 events
        costs = {}
        for mode in ("redacted", "raw_vault"):
            cname = f"dl_rawev_{mode}_{os.getpid()}"
            bench_conf = f"""
input {{
  generator {{
    count => 50000
    lines => ['{{"resource":{{"attributes":{{"service.name":"payments"}}}},"body":{{"text":"Payment 101 processed"}},"attributes":{{"user":{{"email":"a@b.c"}},"card":"4111-1111"}}}}']
    codec => json
  }}
}}
filter {{
  ruby {{
    id => "prep"
    code => 'event.set("[@metadata][d]", {{"flow" => "f", "out" => {{"s3_vault" => "v/"}}, "archive_payload_mode" => "{mode}", "redact" => ["[attributes][user][email]"], "sample_permille" => 1000, "drop" => false, "shadow" => false}})'
  }}
  ruby {{
    id => "act"
    path => "/rb/actions.rb"
    script_params => {{ "archive_sinks" => "s3_vault" }}
  }}
}}
output {{ null {{}} }}
"""
            (conf_dir / f"cost_{mode}.conf").write_text(bench_conf, encoding="utf-8")
            subprocess.run([rt, "rm", "-f", cname], capture_output=True)
            subprocess.run(
                [
                    rt,
                    "run",
                    "-d",
                    "--name",
                    cname,
                    "--cpus",
                    "1",
                    "-p",
                    "19621:9600",
                    "-e",
                    "LS_JAVA_OPTS=-Xms1g -Xmx1g",
                    "-e",
                    "XPACK_MONITORING_ENABLED=false",
                    "-v",
                    f"{LOGSTASH_DIR}:/rb:ro",
                    "-v",
                    f"{conf_dir}:/conf:ro",
                    LOGSTASH_IMAGE,
                    "-f",
                    f"/conf/cost_{mode}.conf",
                    "--pipeline.workers",
                    "1",
                ],
                check=True,
                capture_output=True,
            )
            try:
                dl = time.time() + 90
                while time.time() < dl:
                    try:
                        _, st = _http_json("http://127.0.0.1:19621/_node/stats/pipelines/main")
                        p = st["pipelines"]["main"]
                        plugins = p["plugins"]["filters"]
                        act = next(x for x in plugins if x.get("id") == "act")
                        if act["events"]["out"] >= 50_000:
                            costs[mode] = (act["events"]["duration_in_millis"] * 1000.0) / act["events"]["out"]
                            break
                    except Exception:
                        pass
                    time.sleep(0.25)
                else:
                    raise AssertionError(f"raw_event cost run timed out for {mode}")
            finally:
                subprocess.run([rt, "rm", "-f", cname], capture_output=True)

        delta_us = costs["raw_vault"] - costs["redacted"]
        print(
            f"RAW_EVENT_COST redacted={costs['redacted']:.2f}us/ev "
            f"raw_vault={costs['raw_vault']:.2f}us/ev delta={delta_us:.2f}us/ev"
        )
        assert costs["raw_vault"] > 0 and costs["redacted"] > 0
    finally:
        for cname in (s3_name, es_name):
            subprocess.run([rt, "rm", "-f", cname], capture_output=True)
        subprocess.run([rt, "network", "rm", net_name], capture_output=True)
        shutil.rmtree(work, ignore_errors=True)
