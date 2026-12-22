#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Logstash 9.5.2 JRuby hot-path tests: Task 1 (tracer, identity, sampling, reload) & Task 3 (parity, bench)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

import pytest

from PipelineManager.decision_layer import bundle_compiler, conformance, contracts, drain_engine

REPO_ROOT = Path(__file__).resolve().parents[3]
LOGSTASH_DIR = REPO_ROOT / "src" / "logstashui" / "PipelineManager" / "decision_layer" / "logstash"
SNAPSHOT_ROUTE_RB = LOGSTASH_DIR / "snapshot_route.rb"
ACTIONS_RB = LOGSTASH_DIR / "actions.rb"
LOGSTASH_IMAGE = "docker.elastic.co/logstash/logstash:9.5.2"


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


def _compute_engine_id(snapshot_bytes: bytes, actions_bytes: bytes) -> str:
    return hashlib.sha256(snapshot_bytes + b"\x00" + actions_bytes).hexdigest()[:12]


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
    conformance_bytes: bytes | None = None,
    dir_suffix: str = "",
) -> str:
    if conformance_bytes is None:
        conformance_bytes = _make_conformance_json(
            compiled_files,
            [
                {
                    "resource": {"attributes": {"service.name": "checkout"}},
                    "body": {"text": "Order 42 placed"},
                    "attributes": {"http.status_code": 200},
                }
            ],
        )
    payloads = dict(compiled_files)
    payloads["conformance.json"] = conformance_bytes
    file_hashes = {
        name: hashlib.sha256(data).hexdigest() for name, data in sorted(payloads.items())
    }
    manifest = {
        "format": 1,
        "release_seq": seq,
        "engine_id": engine_id,
        "sink_ids": sorted(sink_ids),
        "files": file_hashes,
    }
    manifest_bytes = json.dumps(manifest, sort_keys=True).encode("utf-8")
    digest8 = hashlib.sha256(manifest_bytes).hexdigest()[:8]
    rel_name = f"release_{seq}_{digest8}{dir_suffix}"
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


def _build_standard_release(seq: int = 1):
    registry = contracts.SinkRegistry(
        [
            contracts.SinkDefinition(id="es_main", kind="elasticsearch"),
            contracts.SinkDefinition(id="s3_std", kind="s3", provider="s3", vault=False),
            contracts.SinkDefinition(id="s3_vault", kind="s3", provider="s3", vault=True),
        ]
    )
    miner = drain_engine.DrainMiner(masking_enabled=True)
    for msg in (
        "Order 101 placed",
        "Order 102 placed",
        "Vault secret 101 received",
        "Vault secret 102 received",
        "Sampled ping 1",
        "Sampled ping 2",
    ):
        miner.add_log_message(msg)

    # Compute exact fingerprints for binding (including ECS/file input fields added by Logstash file input)
    ev_order = {
        "resource": {"attributes": {"service.name": "checkout"}},
        "body": {"text": "Order 101 placed"},
        "attributes": {"http.status_code": 503},
        "event": {"original": "raw line 101"},
        "log": {"file": {"path": "/data/events.ndjson"}},
    }
    ev_vault = {
        "resource": {"attributes": {"service.name": "payments"}},
        "body": {"text": "Vault secret 101 received"},
        "attributes": {"user": {"email": "alice@example.com"}, "card": "4111-1111-1111-1234"},
        "event": {"original": "secret@example.com 4111-secret"},
        "log": {"file": {"path": "/data/events.ndjson"}},
    }
    ev_sample = {
        "resource": {"attributes": {"service.name": "heartbeat"}},
        "body": {"text": "Sampled ping 1"},
        "event": {"original": "ping 1"},
        "log": {"file": {"path": "/data/events.ndjson"}},
    }
    ev_struct = {
        "resource": {"attributes": {"service.name": "checkout"}},
        "event": {"name": "cart.empty", "original": "cart.empty"},
        "body": {"items": 0},
        "log": {"file": {"path": "/data/events.ndjson"}},
    }

    fp_order = bundle_compiler.compute_fingerprint(ev_order)
    fp_vault = bundle_compiler.compute_fingerprint(ev_vault)
    fp_sample = bundle_compiler.compute_fingerprint(ev_sample)
    fp_struct = bundle_compiler.compute_fingerprint(ev_struct)

    t_order = f"t{miner.match('Order 101 placed').cluster_id}"
    t_vault = f"t{miner.match('Vault secret 101 received').cluster_id}"
    t_sample = f"t{miner.match('Sampled ping 1').cluster_id}"

    flows = [
        contracts.FlowDefinition(
            flow="crit_ops",
            precedence=10,
            out={"es_main": "logs-crit"},
        ),
        contracts.FlowDefinition(
            flow="normal_ops",
            precedence=20,
            out={"es_main": "logs-ops"},
        ),
        contracts.FlowDefinition(
            flow="vault_redact_sample",
            precedence=30,
            out={"s3_vault": "vault/", "s3_std": "std/", "es_main": "logs-pay"},
            archive_payload_mode="raw_vault",
            trust_tier="high",
            human_approval_id="APR-1",
            redact=["[attributes][user][email]", "[attributes][card]"],
            sample_permille=100,
        ),
        contracts.FlowDefinition(
            flow="sample_only",
            precedence=40,
            out={"es_main": "logs-hb"},
            sample_permille=100,
        ),
        contracts.FlowDefinition(
            flow="struct_ops",
            precedence=50,
            out={"es_main": "logs-struct"},
        ),
    ]
    bindings = [
        bundle_compiler.BindingSpec(
            fingerprint_key=bundle_compiler.format_fingerprint_key(
                fp_order.source_identity, fp_order.fieldset_hash, t_order, 1
            ),
            flow="crit_ops",
            when={"op": "gte", "field": "attributes.http.status_code", "value": 500},
        ),
        bundle_compiler.BindingSpec(
            fingerprint_key=bundle_compiler.format_fingerprint_key(
                fp_order.source_identity, fp_order.fieldset_hash, t_order, 1
            ),
            flow="normal_ops",
            when=None,
        ),
        bundle_compiler.BindingSpec(
            fingerprint_key=bundle_compiler.format_fingerprint_key(
                fp_vault.source_identity, fp_vault.fieldset_hash, t_vault, 1
            ),
            flow="vault_redact_sample",
        ),
        bundle_compiler.BindingSpec(
            fingerprint_key=bundle_compiler.format_fingerprint_key(
                fp_sample.source_identity, fp_sample.fieldset_hash, t_sample, 1
            ),
            flow="sample_only",
        ),
        bundle_compiler.BindingSpec(
            fingerprint_key=fp_struct.fingerprint_key,
            flow="struct_ops",
        ),
    ]
    rel_input = bundle_compiler.ReleaseInput(
        flows=flows,
        bindings=bindings,
        sink_registry=registry,
        drain_miner=miner,
        min_support=1,
    )
    compiled = bundle_compiler.compile_release(rel_input)
    return registry, compiled, [ev_order, ev_vault, ev_sample, ev_struct]


def _run_logstash_oneshot(
    rt: str,
    bundles_root: Path,
    rb_dir: Path,
    input_events: list[dict],
    pipeline_conf: str,
    *,
    network_none: bool = True,
    timeout: int = 120,
) -> tuple[int, str, Path]:
    work = Path(tempfile.mkdtemp(prefix="dl_ls_"))
    os.chmod(work, 0o777)
    data_dir = work / "data"
    out_dir = work / "out"
    conf_dir = work / "conf"
    for d in (data_dir, out_dir, conf_dir):
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o777)

    (data_dir / "events.ndjson").write_text(
        "\n".join(json.dumps(ev) for ev in input_events) + "\n", encoding="utf-8"
    )
    (conf_dir / "pipeline.conf").write_text(pipeline_conf, encoding="utf-8")

    cname = f"dl_test_{os.getpid()}_{time.time_ns()}"
    cmd = [
        rt,
        "run",
        "--rm",
        "--name",
        cname,
        "--hostname",
        "dl-test-node",
        "-e",
        "LS_JAVA_OPTS=-Xms1g -Xmx1g",
        "-e",
        "XPACK_MONITORING_ENABLED=false",
        "-v",
        f"{bundles_root}:/rel",
        "-v",
        f"{rb_dir}:/rb:ro",
        "-v",
        f"{data_dir}:/data:ro",
        "-v",
        f"{out_dir}:/out",
        "-v",
        f"{conf_dir}:/conf:ro",
    ]
    if network_none:
        cmd += ["--network", "none"]
    cmd += [
        LOGSTASH_IMAGE,
        "-f",
        "/conf/pipeline.conf",
        "--pipeline.workers",
        "1",
        "--pipeline.ordered",
        "true",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return proc.returncode, proc.stdout + "\n" + proc.stderr, work


def _inspect_filter_conf(engine_id: str, sinks_csv: str, pipeline_id: str = "main", poll_ms: int = 250) -> str:
    return f"""
input {{
  file {{
    path => "/data/events.ndjson"
    mode => "read"
    sincedb_path => "/dev/null"
    codec => json
    file_completed_action => "log"
    file_completed_log_path => "/tmp/done.log"
    exit_after_read => true
  }}
}}
filter {{
  ruby {{
    path => "/rb/snapshot_route.rb"
    script_params => {{
      "release_dir" => "/rel"
      "pipeline_id" => "{pipeline_id}"
      "engine_id" => "{engine_id}"
      "sinks" => "{sinks_csv}"
      "poll_ms" => "{poll_ms}"
    }}
  }}
  ruby {{
    code => '
      event.set("_dl_d", event.get("[@metadata][d]"))
      event.set("_dl_seq", event.get("[@metadata][release_seq]"))
      event.set("_dl_fp", event.get("[@metadata][fp]"))
      event.set("_dl_hdoc", event.get("[@metadata][holding_doc_id]"))
      event.set("_dl_cand", event.get("[@metadata][decision_layer]"))
      event.set("_dl_skey", event.get("[@metadata][sample_key]"))
    '
  }}
  ruby {{
    path => "/rb/actions.rb"
    script_params => {{
      "archive_sinks" => "s3_std,s3_vault"
    }}
  }}
  ruby {{
    code => '
      event.set("_dl_raw", event.get("[@metadata][raw_event]"))
      event.set("_dl_arch_only", event.get("[@metadata][archive_only]"))
    '
  }}
}}
output {{
  file {{
    path => "/out/result.ndjson"
    codec => json_lines
  }}
}}
"""


def test_tracer_no_network_no_mutation_and_actions():
    assert SNAPSHOT_ROUTE_RB.is_file(), f"Missing {SNAPSHOT_ROUTE_RB}"
    assert ACTIONS_RB.is_file(), f"Missing {ACTIONS_RB}"
    rt = _detect_container_runtime()
    registry, compiled, vec_events = _build_standard_release(seq=1)
    engine_id = _compute_engine_id(SNAPSHOT_ROUTE_RB.read_bytes(), ACTIONS_RB.read_bytes())

    bundles_root = Path(tempfile.mkdtemp(prefix="dl_rel_"))
    os.chmod(bundles_root, 0o777)
    try:
        (bundles_root / "status").mkdir(exist_ok=True)
        os.chmod(bundles_root / "status", 0o777)
        conf_bytes = _make_conformance_json(compiled, vec_events)
        rel_name = _write_release_dir(
            bundles_root, 1, compiled, engine_id, ["es_main", "s3_std", "s3_vault"], conf_bytes
        )
        _swap_current(bundles_root, rel_name)

        ev_crit = {
            "resource": {"attributes": {"service.name": "checkout"}},
            "body": {"text": "Order   999   placed"},
            "attributes": {"http.status_code": 503},
            "event": {"original": "raw line 999"},
        }
        ev_normal = {
            "resource": {"attributes": {"service.name": "checkout"}},
            "body": {"text": "Order\u00a0888\u3000placed"},
            "attributes": {"http.status_code": 200},
        }
        ev_vault = {
            "resource": {"attributes": {"service.name": "payments"}},
            "body": {"text": "Vault secret 777 received"},
            "attributes": {"user": {"email": "secret@example.com"}, "card": "4111-secret"},
            "event": {"original": "secret@example.com 4111-secret"},
        }
        ev_miss = {
            "resource": {"attributes": {"service.name": "unknown-svc"}},
            "body": {"text": "Totally unseen line 123"},
        }

        rc, logs, work = _run_logstash_oneshot(
            rt,
            bundles_root,
            LOGSTASH_DIR,
            [ev_crit, ev_normal, ev_vault, ev_miss],
            _inspect_filter_conf(engine_id, "es_main,s3_std,s3_vault"),
            network_none=True,
        )
        try:
            assert rc == 0, f"Logstash failed: {logs}"
            out_lines = [
                json.loads(line)
                for line in (work / "out" / "result.ndjson").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            assert len(out_lines) == 4
            by_msg = {d.get("body", {}).get("text"): d for d in out_lines}

            # Raw body text must never be mutated by masking
            r_crit = by_msg["Order   999   placed"]
            assert r_crit["_dl_d"]["flow"] == "crit_ops"
            assert r_crit["_dl_seq"] == 1
            assert r_crit["event"]["original"] == "raw line 999"

            r_norm = by_msg["Order\u00a0888\u3000placed"]
            assert r_norm["_dl_d"]["flow"] == "normal_ops"

            # Raw vault saved unredacted JSON before redaction; redacted fields and [event][original] removed
            r_vault = by_msg["Vault secret 777 received"]
            assert r_vault["_dl_d"]["flow"] == "vault_redact_sample"
            raw_copy = json.loads(r_vault["_dl_raw"])
            assert raw_copy["attributes"]["user"]["email"] == "secret@example.com"
            assert raw_copy["attributes"]["card"] == "4111-secret"
            assert raw_copy["event"]["original"] == "secret@example.com 4111-secret"
            assert "email" not in r_vault.get("attributes", {}).get("user", {})
            assert "card" not in r_vault.get("attributes", {})
            assert "original" not in r_vault.get("event", {})

            # Miss routed to holding with holding_doc_id and candidate parts
            r_miss = by_msg["Totally unseen line 123"]
            assert r_miss["_dl_d"]["flow"] == "holding"
            assert r_miss["_dl_hdoc"]
            assert r_miss["_dl_cand"]["source_identity"] == "unknown-svc"
            assert r_miss["_dl_cand"]["fieldset_hash"]
            assert r_miss["_dl_cand"]["template_key"] == "t_pending"

            status = json.loads((bundles_root / "status" / "main.json").read_text(encoding="utf-8"))
            assert status["state"] == "live"
            assert status["live_seq"] == 1
            assert status["target"] == rel_name
        finally:
            shutil.rmtree(work, ignore_errors=True)
    finally:
        shutil.rmtree(bundles_root, ignore_errors=True)


def test_identity_position_vs_positionless_holding_ids():
    assert SNAPSHOT_ROUTE_RB.is_file()
    rt = _detect_container_runtime()
    registry, compiled, vec_events = _build_standard_release(seq=1)
    engine_id = _compute_engine_id(SNAPSHOT_ROUTE_RB.read_bytes(), ACTIONS_RB.read_bytes())

    bundles_root = Path(tempfile.mkdtemp(prefix="dl_id_"))
    os.chmod(bundles_root, 0o777)
    try:
        (bundles_root / "status").mkdir(exist_ok=True)
        os.chmod(bundles_root / "status", 0o777)
        rel_name = _write_release_dir(
            bundles_root, 1, compiled, engine_id, ["es_main", "s3_std", "s3_vault"]
        )
        _swap_current(bundles_root, rel_name)

        # 1,000 identical position-less lines + 1 positioned event
        events = [
            {
                "resource": {"attributes": {"service.name": "syslog-svc"}},
                "message": "identical missed line",
                "@timestamp": "2026-12-20T12:00:00.000Z",
            }
            for _ in range(1000)
        ]
        positioned_ev = {
            "resource": {"attributes": {"service.name": "filelog-svc"}},
            "message": "positioned missed line",
            "log": {"file": {"path": "/var/log/app.log"}, "offset": 4096},
            "@timestamp": "2026-12-20T12:00:00.000Z",
        }
        events.append(positioned_ev)

        rc1, logs1, work1 = _run_logstash_oneshot(
            rt,
            bundles_root,
            LOGSTASH_DIR,
            events,
            _inspect_filter_conf(engine_id, "es_main,s3_std,s3_vault"),
        )
        rc2, logs2, work2 = _run_logstash_oneshot(
            rt,
            bundles_root,
            LOGSTASH_DIR,
            [positioned_ev],
            _inspect_filter_conf(engine_id, "es_main,s3_std,s3_vault"),
        )
        try:
            assert rc1 == 0, logs1
            assert rc2 == 0, logs2
            out1 = [
                json.loads(line)
                for line in (work1 / "out" / "result.ndjson").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            out2 = [
                json.loads(line)
                for line in (work2 / "out" / "result.ndjson").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            assert len(out1) == 1001
            positionless_ids = [
                d["_dl_hdoc"] for d in out1 if d.get("message") == "identical missed line"
            ]
            assert len(positionless_ids) == 1000
            assert len(set(positionless_ids)) == 1000, "Collision among identical position-less events"

            pos_id_1 = next(d["_dl_hdoc"] for d in out1 if d.get("message") == "positioned missed line")
            pos_id_2 = out2[0]["_dl_hdoc"]
            assert pos_id_1 == pos_id_2, "Positioned event changed holding_doc_id across runs"
        finally:
            shutil.rmtree(work1, ignore_errors=True)
            shutil.rmtree(work2, ignore_errors=True)
    finally:
        shutil.rmtree(bundles_root, ignore_errors=True)


def test_sampling_identical_and_empty_messages_100k():
    assert SNAPSHOT_ROUTE_RB.is_file()
    rt = _detect_container_runtime()
    registry = contracts.SinkRegistry([contracts.SinkDefinition(id="es_main", kind="elasticsearch")])
    miner = drain_engine.DrainMiner(masking_enabled=True)
    miner.add_log_message("heartbeat ok")
    ev_ident = {
        "resource": {"attributes": {"service.name": "hb"}},
        "body": {"text": "heartbeat ok"},
        "event": {"sequence": 0, "original": "heartbeat ok"},
    }
    ev_empty = {
        "resource": {"attributes": {"service.name": "hb"}},
        "body": {"text": ""},
        "event": {"sequence": 0, "original": ""},
    }
    fp_ident = bundle_compiler.compute_fingerprint(ev_ident)
    fp_empty = bundle_compiler.compute_fingerprint(ev_empty)
    tid = f"t{miner.match('heartbeat ok').cluster_id}"

    rel_input = bundle_compiler.ReleaseInput(
        flows=[
            contracts.FlowDefinition(
                flow="hb_sample",
                precedence=10,
                out={"es_main": "logs-hb"},
                sample_permille=100,
            )
        ],
        bindings=[
            bundle_compiler.BindingSpec(
                fingerprint_key=bundle_compiler.format_fingerprint_key(
                    fp_ident.source_identity, fp_ident.fieldset_hash, tid, 1
                ),
                flow="hb_sample",
            ),
            bundle_compiler.BindingSpec(
                fingerprint_key=fp_empty.fingerprint_key,
                flow="hb_sample",
            ),
        ],
        sink_registry=registry,
        drain_miner=miner,
        min_support=1,
    )
    compiled = bundle_compiler.compile_release(rel_input)
    engine_id = _compute_engine_id(SNAPSHOT_ROUTE_RB.read_bytes(), ACTIONS_RB.read_bytes())

    bundles_root = Path(tempfile.mkdtemp(prefix="dl_samp_"))
    os.chmod(bundles_root, 0o777)
    try:
        (bundles_root / "status").mkdir(exist_ok=True)
        os.chmod(bundles_root / "status", 0o777)
        conf_bytes = _make_conformance_json(compiled, [ev_ident, ev_empty])
        rel_name = _write_release_dir(bundles_root, 1, compiled, engine_id, ["es_main"], conf_bytes)
        _swap_current(bundles_root, rel_name)

        # Run 100,000 identical messages AND 100,000 empty messages via generator in one Logstash invocation
        work = Path(tempfile.mkdtemp(prefix="dl_samp_work_"))
        os.chmod(work, 0o777)
        (work / "conf").mkdir()
        (work / "out").mkdir()
        os.chmod(work / "conf", 0o755)
        os.chmod(work / "out", 0o777)
        conf_text = f"""
input {{
  generator {{
    id => "gen_ident"
    count => 100000
    lines => ['{{"resource":{{"attributes":{{"service.name":"hb"}}}},"body":{{"text":"heartbeat ok"}}}}']
    codec => json
  }}
  generator {{
    id => "gen_empty"
    count => 100000
    lines => ['{{"resource":{{"attributes":{{"service.name":"hb"}}}},"body":{{"text":""}}}}']
    codec => json
  }}
}}
filter {{
  ruby {{
    path => "/rb/snapshot_route.rb"
    script_params => {{
      "release_dir" => "/rel"
      "pipeline_id" => "main"
      "engine_id" => "{engine_id}"
      "sinks" => "es_main"
      "poll_ms" => "250"
    }}
  }}
  ruby {{
    path => "/rb/actions.rb"
    script_params => {{ "archive_sinks" => "" }}
  }}
}}
output {{
  if [body][text] == "" {{
    file {{ path => "/out/empty.txt" codec => line {{ format => "1" }} }}
  }} else {{
    file {{ path => "/out/ident.txt" codec => line {{ format => "1" }} }}
  }}
}}
"""
        (work / "conf" / "pipeline.conf").write_text(conf_text, encoding="utf-8")
        try:
            proc = subprocess.run(
                [
                    rt,
                    "run",
                    "--rm",
                    "-e",
                    "LS_JAVA_OPTS=-Xms1g -Xmx1g",
                    "-e",
                    "XPACK_MONITORING_ENABLED=false",
                    "-v",
                    f"{bundles_root}:/rel",
                    "-v",
                    f"{LOGSTASH_DIR}:/rb:ro",
                    "-v",
                    f"{work / 'conf'}:/conf:ro",
                    "-v",
                    f"{work / 'out'}:/out",
                    LOGSTASH_IMAGE,
                    "-f",
                    "/conf/pipeline.conf",
                    "--pipeline.workers",
                    "4",
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert proc.returncode == 0, proc.stdout + proc.stderr
            ident_kept = sum(1 for _ in (work / "out" / "ident.txt").open())
            empty_kept = sum(1 for _ in (work / "out" / "empty.txt").open())
            assert 9000 <= ident_kept <= 11000, f"Identical sampling out of 9-11%: {ident_kept}"
            assert 9000 <= empty_kept <= 11000, f"Empty sampling out of 9-11%: {empty_kept}"
        finally:
            shutil.rmtree(work, ignore_errors=True)
    finally:
        shutil.rmtree(bundles_root, ignore_errors=True)


def test_reload_idle_swap_poller_guard_pending_failed_and_no_release():
    assert SNAPSHOT_ROUTE_RB.is_file()
    rt = _detect_container_runtime()
    registry, compiled1, vec_events = _build_standard_release(seq=1)
    engine_id = _compute_engine_id(SNAPSHOT_ROUTE_RB.read_bytes(), ACTIONS_RB.read_bytes())

    bundles_root = Path(tempfile.mkdtemp(prefix="dl_reload_"))
    os.chmod(bundles_root, 0o777)
    work = Path(tempfile.mkdtemp(prefix="dl_reload_work_"))
    os.chmod(work, 0o777)
    try:
        (bundles_root / "status").mkdir(exist_ok=True)
        os.chmod(bundles_root / "status", 0o777)
        (work / "conf").mkdir()
        (work / "out").mkdir()
        os.chmod(work / "conf", 0o777)
        os.chmod(work / "out", 0o777)

        # (A) Start with NO release at all -> must not crash-loop, must write state="no_release" and route to holding
        conf_no_rel = f"""
input {{
  generator {{
    count => 5
    lines => ['{{"message":"hello world"}}']
    codec => json
  }}
}}
filter {{
  ruby {{
    path => "/rb/snapshot_route.rb"
    script_params => {{
      "release_dir" => "/rel"
      "pipeline_id" => "main"
      "engine_id" => "{engine_id}"
      "sinks" => "es_main,s3_std,s3_vault"
      "poll_ms" => "250"
    }}
  }}
  ruby {{
    code => 'event.set("_flow", event.get("[@metadata][d][flow]"))'
  }}
}}
output {{
  file {{ path => "/out/no_rel.ndjson" codec => json_lines }}
}}
"""
        (work / "conf" / "no_rel.conf").write_text(conf_no_rel, encoding="utf-8")
        proc = subprocess.run(
            [
                rt,
                "run",
                "--rm",
                "-e",
                "LS_JAVA_OPTS=-Xms1g -Xmx1g",
                "-e",
                "XPACK_MONITORING_ENABLED=false",
                "-v",
                f"{bundles_root}:/rel",
                "-v",
                f"{LOGSTASH_DIR}:/rb:ro",
                "-v",
                f"{work / 'conf'}:/conf:ro",
                "-v",
                f"{work / 'out'}:/out",
                LOGSTASH_IMAGE,
                "-f",
                "/conf/no_rel.conf",
                "--pipeline.workers",
                "1",
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        no_rel_status = json.loads((bundles_root / "status" / "main.json").read_text(encoding="utf-8"))
        assert no_rel_status["state"] == "no_release"
        no_rel_lines = [
            json.loads(l) for l in (work / "out" / "no_rel.ndjson").read_text(encoding="utf-8").splitlines()
        ]
        assert len(no_rel_lines) == 5
        assert all(d["_flow"] == "holding" for d in no_rel_lines)

        # (B) Idle traffic (<1s swap), failing vector release, pending release -> live on matching pipeline,
        #     and 20 pipeline reloads leaving exactly 1 poller thread.
        conf1 = _make_conformance_json(compiled1, vec_events)
        rel1 = _write_release_dir(
            bundles_root, 1, compiled1, engine_id, ["es_main", "s3_std", "s3_vault"], conf1
        )
        rel2 = _write_release_dir(
            bundles_root, 2, compiled1, engine_id, ["es_main", "s3_std", "s3_vault"], conf1
        )
        # Failing conformance vector release (seq 3)
        bad_conf = json.loads(conf1.decode("utf-8"))
        bad_conf["vectors"][0]["expected"]["flow"] = "WRONG_FLOW"
        rel3_bad = _write_release_dir(
            bundles_root,
            3,
            compiled1,
            engine_id,
            ["es_main", "s3_std", "s3_vault"],
            json.dumps(bad_conf).encode("utf-8"),
        )
        # Pending release requiring an extra sink `es_archive2` (seq 4)
        rel4_pending = _write_release_dir(
            bundles_root,
            4,
            compiled1,
            engine_id,
            ["es_main", "s3_std", "s3_vault", "es_archive2"],
            conf1,
        )
        _swap_current(bundles_root, rel1)

        # Run a live container with stdin/tcp-free idle generator or http/heartbeat + --config.reload.automatic
        # Using a named background container with stdin open or pipe/heartbeat input so 0 events flow while testing swaps
        cname = f"dl_reload_{os.getpid()}"
        live_conf = f"""
input {{
  file {{
    path => "/out/live_input.ndjson"
    mode => "tail"
    sincedb_path => "/dev/null"
    codec => json
  }}
}}
filter {{
  ruby {{
    path => "/rb/snapshot_route.rb"
    script_params => {{
      "release_dir" => "/rel"
      "pipeline_id" => "main"
      "engine_id" => "{engine_id}"
      "sinks" => "es_main,s3_std,s3_vault"
      "poll_ms" => "250"
    }}
  }}
  ruby {{
    code => '
      alive = Thread.list.count {{ |t| t.alive? && t.name == "dl-poller-main" }}
      File.write("/out/poller_count.txt", alive.to_s)
    '
  }}
}}
output {{
  file {{ path => "/out/live_out.ndjson" codec => json_lines }}
}}
"""
        (work / "out" / "live_input.ndjson").write_text("", encoding="utf-8")
        (work / "conf" / "reload.conf").write_text(live_conf, encoding="utf-8")
        subprocess.run([rt, "rm", "-f", cname], capture_output=True)
        subprocess.run(
            [
                rt,
                "run",
                "-d",
                "--name",
                cname,
                "-p",
                "19611:9600",
                "-e",
                "LS_JAVA_OPTS=-Xms1g -Xmx1g",
                "-e",
                "XPACK_MONITORING_ENABLED=false",
                "-v",
                f"{bundles_root}:/rel",
                "-v",
                f"{LOGSTASH_DIR}:/rb:ro",
                "-v",
                f"{work / 'conf'}:/conf",
                "-v",
                f"{work / 'out'}:/out",
                LOGSTASH_IMAGE,
                "-f",
                "/conf/reload.conf",
                "--config.reload.automatic",
                "--config.reload.interval",
                "1s",
                "--pipeline.workers",
                "1",
            ],
            check=True,
            capture_output=True,
        )
        try:
            # Wait for release 1 live
            deadline = time.time() + 60
            while time.time() < deadline:
                st_path = bundles_root / "status" / "main.json"
                if st_path.exists():
                    st = json.loads(st_path.read_text(encoding="utf-8"))
                    if st.get("state") == "live" and st.get("live_seq") == 1:
                        break
                time.sleep(0.25)
            else:
                raise AssertionError("Logstash did not reach live seq 1")

            # Swap to release 2 with ZERO events flowing; must go live within 1 s
            def _swap_in_container(rel_target: str) -> None:
                subprocess.run(
                    [
                        rt,
                        "exec",
                        cname,
                        "sh",
                        "-c",
                        f"ln -s {rel_target} /rel/current.tmp && mv -Tf /rel/current.tmp /rel/current",
                    ],
                    check=True,
                    capture_output=True,
                )

            t_swap = time.time()
            _swap_in_container(rel2)
            while time.time() - t_swap < 1.0:
                st = json.loads((bundles_root / "status" / "main.json").read_text(encoding="utf-8"))
                if st.get("state") == "live" and st.get("live_seq") == 2 and st.get("target") == rel2:
                    break
                time.sleep(0.05)
            else:
                st = json.loads((bundles_root / "status" / "main.json").read_text(encoding="utf-8"))
                raise AssertionError(f"Idle swap took >= 1.0 s: {st}")

            # Swap to failing release 3 -> must stay live at seq 2 and report failed
            _swap_in_container(rel3_bad)
            deadline = time.time() + 5
            while time.time() < deadline:
                st = json.loads((bundles_root / "status" / "main.json").read_text(encoding="utf-8"))
                if st.get("target") == rel3_bad and st.get("state") == "failed":
                    break
                time.sleep(0.1)
            else:
                st = json.loads((bundles_root / "status" / "main.json").read_text(encoding="utf-8"))
                raise AssertionError(f"Bad release did not report failed: {st}")
            assert st["live_seq"] == 2
            assert st["failed_seq"] == 3

            # Swap to pending release 4 (extra sink es_archive2) -> must report pending, keep live_seq=2
            _swap_in_container(rel4_pending)
            deadline = time.time() + 5
            while time.time() < deadline:
                st = json.loads((bundles_root / "status" / "main.json").read_text(encoding="utf-8"))
                if st.get("target") == rel4_pending and st.get("state") == "pending":
                    break
                time.sleep(0.1)
            else:
                st = json.loads((bundles_root / "status" / "main.json").read_text(encoding="utf-8"))
                raise AssertionError(f"Pending release did not report pending: {st}")
            assert st["live_seq"] == 2
            assert st["pending_seq"] == 4

            # Trigger 20 pipeline reloads and on the 20th reload include `es_archive2` in sinks ->
            # release 4 must become live AND exactly 1 poller thread must exist!
            for r_idx in range(1, 21):
                sinks_val = "es_main,s3_std,s3_vault,es_archive2" if r_idx == 20 else "es_main,s3_std,s3_vault"
                updated = live_conf.replace(
                    '"sinks" => "es_main,s3_std,s3_vault"',
                    f'"sinks" => "{sinks_val}"',
                ) + f"\n# reload {r_idx}\n"
                (work / "conf" / "reload.conf").write_text(updated, encoding="utf-8")
                # Poll Logstash reloads count via API
                target_reloads = r_idx
                dl = time.time() + 15
                while time.time() < dl:
                    try:
                        with urllib.request.urlopen(
                            "http://127.0.0.1:19611/_node/stats/pipelines/main", timeout=2
                        ) as resp:
                            pstats = json.load(resp)["pipelines"]["main"]
                            if (pstats.get("reloads") or {}).get("successes", 0) >= target_reloads:
                                break
                    except Exception:
                        pass
                    time.sleep(0.2)
                else:
                    raise AssertionError(f"Pipeline reload {r_idx} did not complete")

            # After 20th reload, release 4 must be live!
            deadline = time.time() + 5
            while time.time() < deadline:
                st = json.loads((bundles_root / "status" / "main.json").read_text(encoding="utf-8"))
                if st.get("state") == "live" and st.get("live_seq") == 4:
                    break
                time.sleep(0.1)
            else:
                st = json.loads((bundles_root / "status" / "main.json").read_text(encoding="utf-8"))
                raise AssertionError(f"Pending release did not go live on matching pipeline: {st}")

            # Send one event to read alive poller thread count
            with (work / "out" / "live_input.ndjson").open("a", encoding="utf-8") as f:
                f.write(json.dumps({"message": "check poller"}) + "\n")
            deadline = time.time() + 10
            while time.time() < deadline:
                pcount_path = work / "out" / "poller_count.txt"
                # The file can exist before Logstash has written to it: wait for a number.
                raw = pcount_path.read_text(encoding="utf-8").strip() if pcount_path.exists() else ""
                if raw:
                    assert int(raw) == 1, f"poller threads after 20 reloads: {raw}"
                    break
                time.sleep(0.1)
            else:
                raise AssertionError("Did not observe poller_count.txt after 20 reloads")
        finally:
            subprocess.run([rt, "rm", "-f", cname], capture_output=True)
    finally:
        shutil.rmtree(bundles_root, ignore_errors=True)
        shutil.rmtree(work, ignore_errors=True)


def test_conformance_vectors_synthetic_only_and_zero_corpus_overlap():
    cdir = conformance.default_corpus_dir()
    conformance.verify_corpus_sha256(cdir)

    templates = json.loads((cdir / "templates.json").read_text(encoding="utf-8"))
    tree = json.loads((cdir / "tree.json").read_text(encoding="utf-8"))
    masks = json.loads((cdir / "masks.json").read_text(encoding="utf-8"))

    registry = contracts.SinkRegistry(
        [contracts.SinkDefinition(id="es_main", kind="elasticsearch")]
    )
    flows = [
        contracts.FlowDefinition(flow="ops", precedence=10, out={"es_main": "logs-ops"}),
        contracts.FlowDefinition(flow="fallback", precedence=20, out={"es_main": "logs-fb"}),
    ]
    sample_ev = {"resource": {"attributes": {"service.name": "dl-synth-svc"}}, "body": {"text": "x"}}
    fp = bundle_compiler.compute_fingerprint(sample_ev)
    bindings = [
        bundle_compiler.BindingSpec(
            fingerprint_key=bundle_compiler.format_fingerprint_key(
                fp.source_identity, fp.fieldset_hash, f"t{t['id']}", 1
            ),
            flow="ops",
            when={"op": "gte", "field": "attributes.synth_idx", "value": 10},
        )
        for t in templates[:40]
    ]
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

    payload = conformance.build_conformance_vectors(compiled_files)
    vectors = payload["vectors"]
    assert len(vectors) >= 100

    # Collect all text strings shipped inside conformance vectors
    shipped_texts: set[str] = set()
    for v in vectors:
        ev = v["event"]
        msg = ev.get("message")
        if isinstance(msg, str) and msg.strip():
            shipped_texts.add(msg.strip())
        body = ev.get("body")
        if isinstance(body, dict) and isinstance(body.get("text"), str) and body["text"].strip():
            shipped_texts.add(body["text"].strip())
    assert shipped_texts

    # Prove NO shipped vector text occurs in the 204k reference corpus or 2M bench corpus
    for fname in ("ref.ndjson", "bench.ndjson"):
        with (cdir / fname).open("r", encoding="utf-8") as fh:
            for line in fh:
                obj = json.loads(line)
                txt = (obj.get("message") or "").strip()
                assert txt not in shipped_texts, (
                    f"Shipped conformance vector leaked real corpus text from {fname}: {txt!r}"
                )


def test_parity_204k_corpus_and_synthetic_structured_plus_ast_mutation():
    cdir = conformance.default_corpus_dir()
    res = conformance.run_parity_check(cdir)
    assert res["corpus_events"] == 204_000
    assert res["synthetic_events"] >= 70
    assert res["total_events"] >= 204_070
    assert res["mismatches"] == 0, f"Parity mismatches found: {res['mismatch_examples']}"

    # Mutation check: alter one AST operator in Ruby only ('gte' -> strict '>') and prove parity goes red
    work = Path(tempfile.mkdtemp(prefix="dl_ast_mut_"))
    try:
        mut_rb = work / "snapshot_route.rb"
        orig = SNAPSHOT_ROUTE_RB.read_text(encoding="utf-8")
        needle = "when 'gte' then val >= target"
        replacement = "when 'gte' then val > target"
        assert needle in orig
        mut_rb.write_text(orig.replace(needle, replacement, 1), encoding="utf-8")

        mut_res = conformance.run_parity_check(cdir, snapshot_rb=mut_rb)
        assert mut_res["mismatches"] > 0, "Mutating AST operator in Ruby did not cause parity failure"
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_benchmark_100k_rows_8_workers_gates_and_stage_breakdown():
    cdir = conformance.default_corpus_dir()
    res = conformance.run_benchmark(cdir, rows=100_000, workers=8, batch_size=125, reps=1)
    print("BENCHMARK_SUMMARY=" + json.dumps(res, sort_keys=True))

    assert res["lost_events"] == 0, f"Lost events: {res['lost_events']}"
    assert res["skew_events"] == 0, f"Template/decision skew events: {res['skew_events']}"
    assert res["swaps_executed"] >= 1, f"Expected live swaps during benchmark: {res}"
    # MA 2026-12-21: a new release must take effect within 2 s (poll interval included).
    assert res["max_swap_lag_ms"] < 2000, f"Swap lag >= 2000ms: {res['swap_lags_ms']}"

    # MA 2026-12-21: the decision layer may cost at most 50 us of worker CPU per event, measured as
    # Logstash's own per-plugin time for the routing filter plus the action tail. Throughput is
    # not gated: this benchmark is input-bound (the filtered run is often faster than no filter),
    # so a throughput difference measures the machine, not the filter.
    filters = res["runs"]["no_swap"][0]["filters"]
    route_us = filters["snapshot_route"]["us_per_event"]
    actions_us = filters["actions"]["us_per_event"]
    assert route_us is not None and actions_us is not None, filters
    decision_us = route_us + actions_us
    assert decision_us <= 50.0, (
        f"decision layer costs {decision_us:.1f} us/event (route {route_us}, actions {actions_us}), "
        f"over the 50 us budget; stage_breakdown_us={res['stage_breakdown_us']}, "
        f"throughput_loss_pct={res['throughput_loss_pct']} (reported, not gated)"
    )

