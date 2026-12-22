#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""End-to-end integration test for Task 3: live UI + real LogstashAgent + Logstash 9.5.2 container."""

from __future__ import annotations

import base64
import copy
import gzip
import hashlib
import http.server
import io
import json
import os
import shutil
import socket
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import requests
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from PipelineManager.agent_client import poke_decision_release
from PipelineManager.decision_layer import (
    bundle_compiler,
    bundle_signer,
    conformance,
    contracts,
    drain_engine,
    fingerprint,
    pipeline_render,
    release_store,
)
from PipelineManager.models import Connection, EnrollmentToken, Pipeline, Policy

REPO_ROOT = Path(__file__).resolve().parents[3]
AGENT_REPO_ROOT = (REPO_ROOT.parent / "LogstashAgent-decision-layer").resolve()
AGENT_PYTHON = AGENT_REPO_ROOT / ".venv" / "bin" / "python"
LOGSTASH_DIR = REPO_ROOT / "src" / "logstashui" / "PipelineManager" / "decision_layer" / "logstash"
SNAPSHOT_ROUTE_RB = LOGSTASH_DIR / "snapshot_route.rb"
ACTIONS_RB = LOGSTASH_DIR / "actions.rb"
LOGSTASH_IMAGE = "docker.elastic.co/logstash/logstash:9.5.2"

_SAMPLE_LOG_TEXT = "user alice logged in from 10.0.0.1"
_SAMPLE_SERVICE = "e2e-checkout"


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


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
    pytest.skip("No reachable container runtime (podman or docker)")


def _e2e_schema_profiles() -> dict[str, dict]:
    profiles = copy.deepcopy(contracts.DEFAULT_SCHEMA_PROFILES)
    extra_ignore = ["headers", "http", "url", "user_agent", "event.original"]
    for cfg in profiles.values():
        ignored = list(cfg.get("ignored_prefixes", []))
        for item in extra_ignore:
            if item not in ignored:
                ignored.append(item)
        cfg["ignored_prefixes"] = ignored
    return profiles


def _e2e_event(text: str = _SAMPLE_LOG_TEXT, service: str = _SAMPLE_SERVICE) -> dict:
    return {
        "resource": {"attributes": {"service.name": service}},
        "body": {"text": text},
    }


def _make_release_input(
    *,
    sink_registry: contracts.SinkRegistry,
    flows: list[contracts.FlowDefinition],
    bind_to_flow: str | None = None,
    schema_profiles: dict[str, dict] | None = None,
) -> bundle_compiler.ReleaseInput:
    profiles = schema_profiles or _e2e_schema_profiles()
    miner = drain_engine.DrainMiner()
    r = miner.add_log_message(_SAMPLE_LOG_TEXT)
    miner.add_log_message("user bob logged in from 10.0.0.2")
    tkey = f"t{r['cluster_id']}"
    sample_ev = _e2e_event()
    fp = fingerprint.compute_fingerprint(
        sample_ev,
        profiles=profiles,
        template_key=tkey,
        template_version=1,
    )
    bindings: list[bundle_compiler.BindingSpec] = []
    if bind_to_flow:
        bindings.append(
            bundle_compiler.BindingSpec(
                fingerprint_key=fp.fingerprint_key,
                flow=bind_to_flow,
            )
        )
    return bundle_compiler.ReleaseInput(
        flows=flows,
        bindings=bindings,
        sink_registry=sink_registry,
        drain_miner=miner,
        schema_profiles=profiles,
        min_support=2,
    )


def _render_e2e_lscl(
    *,
    http_in_port: int,
    sink_registry: contracts.SinkRegistry,
    bundles_root: Path,
    engine_id: str,
    out_dir: Path,
    poll_ms: int = 200,
) -> str:
    input_block = (
        "input {\n"
        "  http {\n"
        '    id => "decision_e2e_http_in"\n'
        '    host => "0.0.0.0"\n'
        f"    port => {int(http_in_port)}\n"
        '    ecs_compatibility => "disabled"\n'
        "  }\n"
        "}"
    )
    overrides: dict[str, dict[str, str]] = {
        "holding": {"type": "file", "path": str(out_dir / "holding.ndjson")},
    }
    for sid in sink_registry.all_sinks():
        overrides[sid] = {"type": "file", "path": str(out_dir / f"{sid}.ndjson")}
    return pipeline_render.render_decision_pipeline(
        input_block=input_block,
        sink_registry=sink_registry,
        bundles_root=bundles_root,
        engine_id=engine_id,
        pipeline_id="decision_pipe",
        poll_ms=poll_ms,
        output_overrides=overrides,
    )


def _wait_until(predicate, *, timeout: float = 30.0, interval: float = 0.1, desc: str = "condition"):
    deadline = time.monotonic() + timeout
    last_err = None
    while time.monotonic() < deadline:
        try:
            val = predicate()
            if val:
                return val
        except Exception as exc:
            last_err = exc
        time.sleep(interval)
    raise AssertionError(f"Timed out waiting for {desc} after {timeout}s (last_err={last_err})")


def _read_status(bundles_root: Path, pipeline_id: str = "decision_pipe") -> dict | None:
    p = bundles_root / "status" / f"{pipeline_id}.json"
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def _count_lines(path: Path) -> int:
    if not path.is_file():
        return 0
    return sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip())


def _post_event_and_wait(
    *,
    http_in_port: int,
    expected_file: Path,
    marker: str,
    timeout: float = 20.0,
) -> dict:
    before = _count_lines(expected_file)
    ev = _e2e_event()
    ev["attributes"] = {"e2e_marker": marker}
    # Ensure marker does not alter fieldset_hash? Wait: attributes.* DOES participate in fieldset_hash!
    # Keep event schema identical to _e2e_event() and put marker inside the wildcard token of body.text!
    ev = _e2e_event(text=f"user {marker} logged in from 10.0.0.9")

    url = f"http://127.0.0.1:{http_in_port}/"
    deadline = time.monotonic() + timeout
    sent = False
    while time.monotonic() < deadline:
        try:
            resp = requests.post(url, json=ev, timeout=2.0)
            if resp.status_code < 300:
                sent = True
                break
        except requests.RequestException:
            pass
        time.sleep(0.25)
    assert sent, f"Failed to POST event to Logstash HTTP input at {url}"

    def _arrived():
        if not expected_file.is_file():
            return None
        lines = [ln for ln in expected_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if len(lines) <= before:
            return None
        for ln in lines[before:]:
            if marker in ln:
                return json.loads(ln)
        return None

    return _wait_until(_arrived, timeout=timeout, interval=0.15, desc=f"event {marker} in {expected_file.name}")


def _build_malicious_tarball(
    *,
    priv: Ed25519PrivateKey,
    seq: int,
    engine_id: str,
    snap_bytes: bytes,
    actions_bytes: bytes,
    tamper_member: tuple[str, bytes] | None = None,
    override_member_name: tuple[str, str] | None = None,
    symlink_member: tuple[str, str] | None = None,
) -> bytes:
    members: dict[str, bytes] = {
        "schema_profiles.json": json.dumps(_e2e_schema_profiles()).encode("utf-8"),
        "masks.json": b"[]",
        "tree.json": b"{}",
        "templates.json": b"[]",
        "decisions.json": json.dumps({"flows": {}, "bindings": {}}).encode("utf-8"),
        "conformance.json": json.dumps({"format": 1, "vectors": []}).encode("utf-8"),
        "engine/snapshot_route.rb": snap_bytes,
        "engine/actions.rb": actions_bytes,
    }
    manifest = {
        "format": 1,
        "release_seq": int(seq),
        "engine_id": engine_id,
        "sink_ids": ["es_logs"],
        "files": {k: hashlib.sha256(v).hexdigest() for k, v in sorted(members.items())},
    }
    raw_manifest = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    raw_sig = priv.sign(raw_manifest)
    all_members: dict[str, bytes] = {
        **members,
        "manifest.json": raw_manifest,
        "manifest.sig": raw_sig,
    }
    if tamper_member is not None:
        all_members[tamper_member[0]] = tamper_member[1]

    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz_fh:
        with tarfile.open(fileobj=gz_fh, mode="w") as tf:
            for name, payload in sorted(all_members.items()):
                if symlink_member and name == symlink_member[0]:
                    continue
                arcname = override_member_name[1] if (override_member_name and name == override_member_name[0]) else name
                ti = tarfile.TarInfo(name=arcname)
                ti.size = len(payload)
                ti.mode = 0o644
                tf.addfile(ti, io.BytesIO(payload))
            if symlink_member:
                ti = tarfile.TarInfo(name=symlink_member[0])
                ti.type = tarfile.SYMTYPE
                ti.linkname = symlink_member[1]
                tf.addfile(ti)
    return buf.getvalue()


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_decision_release_end_to_end_with_live_agent_and_logstash(
    tmp_path,
    monkeypatch,
    settings,
    live_server,
):
    if not AGENT_PYTHON.is_file():
        pytest.skip(f"LogstashAgent virtualenv python not found at {AGENT_PYTHON}")
    rt = _detect_container_runtime()
    chk = subprocess.run([rt, "image", "exists", LOGSTASH_IMAGE], capture_output=True)
    if chk.returncode != 0:
        pytest.skip(f"Container image {LOGSTASH_IMAGE} not pulled locally")

    # Configure LogstashUI for plain HTTP & throwaway release storage
    monkeypatch.setenv("LOGSTASHUI_INSECURE_HTTP", "true")
    settings.DECISION_RELEASES_DIR = str(tmp_path / "ui_releases")
    settings.SECURE_SSL_REDIRECT = False
    settings.ALLOWED_HOSTS = ["*"]

    # Shared host directories (mounted at identical paths inside Podman container)
    work_root = Path(tempfile.mkdtemp(prefix="dl_e2e_"))
    os.chmod(work_root, 0o777)
    settings_dir = work_root / "settings"
    conf_d = settings_dir / "conf.d"
    bundles_root = settings_dir / "decision_bundles"
    status_dir = bundles_root / "status"
    logs_dir = work_root / "logs"
    bin_dir = work_root / "bin"
    out_dir = work_root / "out"
    state_dir = work_root / "agent_state"
    for d in (settings_dir, conf_d, bundles_root, status_dir, logs_dir, bin_dir, out_dir, state_dir):
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o777)

    agent_port = _free_tcp_port()
    http_in_port = _free_tcp_port()
    ls_api_port = _free_tcp_port()

    logstash_yml_text = (
        "config.reload.automatic: true\n"
        "config.reload.interval: 1s\n"
        "xpack.management.enabled: false\n"
        'api.http.host: "0.0.0.0"\n'
        f"api.http.port: {ls_api_port}\n"
        'path.data: "/tmp/ls-data"\n'
        'path.logs: "/tmp/ls-logs"\n'
    )
    jvm_options_text = (
        "-Xms1g\n"
        "-Xmx1g\n"
        "-Djava.awt.headless=true\n"
        "-Dfile.encoding=UTF-8\n"
        "-Djruby.compile.invokedynamic=true\n"
        "-Djava.security.egd=file:/dev/urandom\n"
    )
    log4j2_text = (
        "appender.console.type = Console\n"
        "appender.console.name = plain_console\n"
        "appender.console.layout.type = PatternLayout\n"
        "appender.console.layout.pattern = [%d{ISO8601}][%-5p][%-25c{1.}] %m%n\n"
        "rootLogger.level = info\n"
        "rootLogger.appenderRef.console.ref = plain_console\n"
    )
    (settings_dir / "logstash.yml").write_text(logstash_yml_text, encoding="utf-8")
    (settings_dir / "jvm.options").write_text(jvm_options_text, encoding="utf-8")
    (settings_dir / "log4j2.properties").write_text(log4j2_text, encoding="utf-8")
    (settings_dir / "pipelines.yml").write_text("[]\n", encoding="utf-8")
    for fn in ("logstash.yml", "jvm.options", "log4j2.properties", "pipelines.yml"):
        os.chmod(settings_dir / fn, 0o644)

    agent_cfg_path = work_root / "logstash-agent.yml"
    agent_cfg_path.write_text(
        f"mode: packaged\nport: {agent_port}\nlogstash_api_port: {ls_api_port}\n"
        f"logstash_settings: {settings_dir}/\nlogstash_log_path: {logs_dir}\n",
        encoding="utf-8",
    )

    # Initial sink registry & engine_id_1
    snap_v1 = SNAPSHOT_ROUTE_RB.read_bytes()
    actions_v1 = ACTIONS_RB.read_bytes()
    engine_id_1 = pipeline_render.compute_engine_id(snap_v1, actions_v1)

    sink_es_logs = contracts.SinkDefinition(
        id="es_logs",
        kind="elasticsearch",
        config={"hosts": ["https://es.example:9200"], "index": "logs-e2e"},
    )
    sink_es_audit = contracts.SinkDefinition(
        id="es_audit",
        kind="elasticsearch",
        config={"hosts": ["https://es.example:9200"], "index": "audit-e2e"},
    )
    registry_v1 = contracts.SinkRegistry([sink_es_logs])
    initial_lscl = _render_e2e_lscl(
        http_in_port=http_in_port,
        sink_registry=registry_v1,
        bundles_root=bundles_root,
        engine_id=engine_id_1,
        out_dir=out_dir,
    )

    # Seed engine_id_1 initially so Logstash can boot with decision_pipe BEFORE any release exists
    eng1_dir = bundles_root / "engine" / engine_id_1
    eng1_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(bundles_root / "engine", 0o755)
    os.chmod(eng1_dir, 0o755)
    (eng1_dir / "snapshot_route.rb").write_bytes(snap_v1)
    (eng1_dir / "actions.rb").write_bytes(actions_v1)
    os.chmod(eng1_dir / "snapshot_route.rb", 0o644)
    os.chmod(eng1_dir / "actions.rb", 0o644)

    policy = Policy.objects.create(
        name="E2E Decision Policy",
        policy_type=Policy.PolicyType.PACKAGED,
        settings_path=str(settings_dir),
        logs_path=str(logs_dir),
        binary_path=str(bin_dir),
        agent_api_port=agent_port,
        logstash_api_port=ls_api_port,
        logstash_yml=logstash_yml_text,
        jvm_options=jvm_options_text,
        log4j2_properties=log4j2_text,
        current_revision_number=1,
    )
    pipe_obj = Pipeline.objects.create(
        policy=policy,
        name="decision_pipe",
        lscl=initial_lscl,
        revision_number=1,
    )
    tok = EnrollmentToken.objects.create(
        policy=policy,
        token="e2e-enroll-token-1",
    )
    encoded_tok = base64.b64encode(
        json.dumps({"enrollment_token": tok.token}).encode("utf-8")
    ).decode("utf-8")

    agent_env = {
        **os.environ,
        "LOGSTASH_AGENT_STATE_DIR": str(state_dir),
        "LOGSTASH_AGENT_CONFIG": str(agent_cfg_path),
        "LOGSTASH_AGENT_CALLBACK_HOST": "127.0.0.1",
        "PYTHONPATH": str(AGENT_REPO_ROOT / "src"),
    }

    # 1. Real agent enrollment CLI against live_server
    enroll_proc = subprocess.run(
        [
            str(AGENT_PYTHON),
            "-m",
            "logstashagent.main",
            "--enroll",
            encoded_tok,
            "--logstash-ui-url",
            live_server.url,
            "--yes",
        ],
        cwd=str(AGENT_REPO_ROOT),
        env=agent_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert enroll_proc.returncode == 0, f"Enroll failed:\n{enroll_proc.stdout}\n{enroll_proc.stderr}"

    conn = Connection.objects.get(policy=policy, connection_type=Connection.ConnectionType.AGENT)
    conn.agent_api_port = agent_port
    conn.logstash_api_port = ls_api_port
    conn.save(update_fields=["agent_api_port", "logstash_api_port"])
    assert conn.get_agent_inbound_key()

    # 2. Start real agent HTTP server + check-in loop in subprocess
    agent_runner_code = (
        "import os, time, threading, uvicorn\n"
        "from pathlib import Path\n"
        "from logstashagent import agent_state, controller, logstash_supervisor, main, tls_trust\n"
        "agent_state.configure_state_dir(Path(os.environ['LOGSTASH_AGENT_STATE_DIR']))\n"
        "main.AGENT_CONFIG = main.load_agent_config()\n"
        "controller.heal_legacy_systemd_units_on_checkin = lambda *a, **k: None\n"
        "controller.heal_stale_logstash_launch = lambda *a, **k: None\n"
        "controller.restart_logstash = lambda *a, **k: True\n"
        "logstash_supervisor.start_supervised_logstash = lambda *a, **k: None\n"
        "logstash_supervisor.shutdown_supervisor = lambda *a, **k: None\n"
        "tls_trust.start_ui_ca_bootstrap_loop = lambda *a, **k: None\n"
        "def _loop():\n"
        "    while True:\n"
        "        try:\n"
        "            controller.check_in()\n"
        "        except Exception as e:\n"
        "            print('CHECKIN_ERR:', e, flush=True)\n"
        "        time.sleep(0.5)\n"
        "t = threading.Thread(target=_loop, daemon=True)\n"
        "t.start()\n"
        f"uvicorn.run(main.app, host='127.0.0.1', port={agent_port}, log_level='warning')\n"
    )
    agent_proc = subprocess.Popen(
        [str(AGENT_PYTHON), "-c", agent_runner_code],
        cwd=str(AGENT_REPO_ROOT),
        env=agent_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    cname = f"dl_e2e_{os.getpid()}_{int(time.time())}"
    container_started = False
    try:
        # Wait for agent API + initial check-in writing decision_pipe.conf + pipelines.yml
        _wait_until(
            lambda: requests.get(f"http://127.0.0.1:{agent_port}/", timeout=1.0).status_code == 200,
            timeout=20.0,
            desc="agent health endpoint",
        )
        _wait_until(
            lambda: (conf_d / "decision_pipe.conf").is_file() and "decision_pipe" in (settings_dir / "pipelines.yml").read_text(encoding="utf-8"),
            timeout=15.0,
            desc="agent initial pipeline materialization",
        )

        # 3. Start real Logstash 9.5.2 container over the shared settings_dir / bundles_root
        cmd = [
            rt,
            "run",
            "-d",
            "--rm",
            "--name",
            cname,
            "--hostname",
            "dl-e2e-node",
            "-e",
            "LS_JAVA_OPTS=-Xms1g -Xmx1g",
            "-e",
            "XPACK_MONITORING_ENABLED=false",
            "-p",
            f"127.0.0.1:{http_in_port}:{http_in_port}",
            "-p",
            f"127.0.0.1:{ls_api_port}:{ls_api_port}",
            "-v",
            f"{settings_dir}:{settings_dir}:rw",
            "-v",
            f"{out_dir}:{out_dir}:rw",
            LOGSTASH_IMAGE,
            "--path.settings",
            str(settings_dir),
        ]
        up = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        assert up.returncode == 0, f"Container start failed: {up.stdout}\n{up.stderr}"
        container_started = True

        # --- Scenario A: Node with no release routes events to holding ---
        st0 = _wait_until(
            lambda: (_read_status(bundles_root) or {}).get("state") == "no_release",
            timeout=90.0,
            interval=0.25,
            desc="Logstash initial no_release status",
        )
        assert st0
        _wait_until(
            lambda: (conn.refresh_from_db() or True) and conn.decision_release_state == "no_release",
            timeout=10.0,
            desc="check-in reports no_release",
        )
        ev_no_rel = _post_event_and_wait(
            http_in_port=http_in_port,
            expected_file=out_dir / "holding.ndjson",
            marker="norel1",
        )
        assert ev_no_rel["body"]["text"].endswith("norel1") or "norel1" in json.dumps(ev_no_rel)

        # --- Scenario B: Happy path publish + poke + <1s poke-to-live latency (D-08) ---
        flows_v1 = [
            contracts.FlowDefinition(flow="route_logs", precedence=10, out={"es_logs": "logs-e2e"})
        ]
        rel1 = release_store.publish_release(
            _make_release_input(
                sink_registry=registry_v1,
                flows=flows_v1,
                bind_to_flow="route_logs",
            ),
            notify=False,
        )
        assert rel1.release_seq == 1

        t_poke0 = time.monotonic()
        assert poke_decision_release(conn, rel1.release_seq, async_spawn=False) is True
        st1 = _wait_until(
            lambda: (
                (s := _read_status(bundles_root))
                and s.get("state") == "live"
                and s.get("live_seq") == 1
                and s
            ),
            timeout=10.0,
            interval=0.05,
            desc="Logstash live seq=1 after poke",
        )
        poke_to_live_s = time.monotonic() - t_poke0
        print(f"E2E POKE_TO_LIVE_LATENCY_SEC={poke_to_live_s:.4f}")
        assert poke_to_live_s < 1.0, f"Poke-to-live latency {poke_to_live_s:.3f}s exceeded 1.0s target (D-08)"
        assert st1["live_seq"] == 1

        _wait_until(
            lambda: (conn.refresh_from_db() or True)
            and conn.decision_release_state == "live"
            and conn.decision_live_seq == 1
            and conn.decision_signing_key_sha256
            == bundle_signer.get_or_create_signing_state().public_key_sha256,
            timeout=10.0,
            desc="check-in reports live seq=1",
        )

        _post_event_and_wait(
            http_in_port=http_in_port,
            expected_file=out_dir / "es_logs.ndjson",
            marker="happy1",
        )

        # --- Scenario C: Revoke fingerprint -> event goes to holding ---
        rel2 = release_store.publish_release(
            _make_release_input(
                sink_registry=registry_v1,
                flows=flows_v1,
                bind_to_flow=None,
            ),
            notify=False,
        )
        assert rel2.release_seq == 2
        assert poke_decision_release(conn, 2, async_spawn=False) is True
        _wait_until(
            lambda: (s := _read_status(bundles_root)) and s.get("state") == "live" and s.get("live_seq") == 2,
            timeout=10.0,
            interval=0.05,
            desc="Logstash live seq=2 (revoked)",
        )
        _post_event_and_wait(
            http_in_port=http_in_port,
            expected_file=out_dir / "holding.ndjson",
            marker="revoked2",
        )

        # --- Scenario D: Add sink + publish release + pipeline text -> live in same check-in cycle without second publish ---
        registry_v2 = contracts.SinkRegistry([sink_es_logs, sink_es_audit])
        flows_v2 = [
            contracts.FlowDefinition(flow="route_audit", precedence=10, out={"es_audit": "audit-e2e"})
        ]
        rel3 = release_store.publish_release(
            _make_release_input(
                sink_registry=registry_v2,
                flows=flows_v2,
                bind_to_flow="route_audit",
            ),
            notify=False,
        )
        assert rel3.release_seq == 3
        pipe_obj.lscl = _render_e2e_lscl(
            http_in_port=http_in_port,
            sink_registry=registry_v2,
            bundles_root=bundles_root,
            engine_id=engine_id_1,
            out_dir=out_dir,
        )
        pipe_obj.revision_number = 2
        pipe_obj.save()
        policy.current_revision_number = 2
        policy.save()

        _wait_until(
            lambda: (s := _read_status(bundles_root))
            and s.get("state") == "live"
            and s.get("live_seq") == 3
            and "es_audit" in (conf_d / "decision_pipe.conf").read_text(encoding="utf-8"),
            timeout=25.0,
            interval=0.2,
            desc="Logstash live seq=3 with added es_audit sink",
        )
        _post_event_and_wait(
            http_in_port=http_in_port,
            expected_file=out_dir / "es_audit.ndjson",
            marker="newsink3",
        )

        # --- Scenario E: Changed .rb script (engine_id change) -> live in same check-in cycle without second publish ---
        snap_v2 = snap_v1 + b"\n# e2e engine v2\n"
        engine_id_2 = pipeline_render.compute_engine_id(snap_v2, actions_v1)
        assert engine_id_2 != engine_id_1
        assert not (bundles_root / "engine" / engine_id_2).exists()

        rel4 = release_store.publish_release(
            _make_release_input(
                sink_registry=registry_v2,
                flows=flows_v1,
                bind_to_flow="route_logs",
            ),
            snapshot_route_bytes=snap_v2,
            actions_bytes=actions_v1,
            notify=False,
        )
        assert rel4.release_seq == 4
        pipe_obj.lscl = _render_e2e_lscl(
            http_in_port=http_in_port,
            sink_registry=registry_v2,
            bundles_root=bundles_root,
            engine_id=engine_id_2,
            out_dir=out_dir,
        )
        pipe_obj.revision_number = 3
        pipe_obj.save()
        policy.current_revision_number = 3
        policy.save()

        _wait_until(
            lambda: (s := _read_status(bundles_root))
            and s.get("state") == "live"
            and s.get("live_seq") == 4
            and s.get("engine_id") == engine_id_2
            and (bundles_root / "engine" / engine_id_2 / "snapshot_route.rb").is_file(),
            timeout=25.0,
            interval=0.2,
            desc="Logstash live seq=4 with changed engine_id_2",
        )
        rel4_target = os.readlink(bundles_root / "current")
        assert rel4_target.startswith("release_4_")
        _post_event_and_wait(
            http_in_port=http_in_port,
            expected_file=out_dir / "es_logs.ndjson",
            marker="newengine4",
        )

        # --- Scenario F: Live HTTP & archive attacks on real port + server ---
        poke_url = f"http://127.0.0.1:{agent_port}/_logstash/decision-release/poke"
        # 1. No key / wrong key on agent poke
        assert requests.post(poke_url, json={"release_seq": 4}, timeout=2.0).status_code == 401
        assert (
            requests.post(
                poke_url,
                json={"release_seq": 4},
                headers={"Authorization": "ApiKey wrong-inbound-key"},
                timeout=2.0,
            ).status_code
            == 401
        )

        # 2. No key / wrong key / path traversal on UI release endpoint
        dl_url = f"{live_server.url}/ConnectionManager/DecisionRelease/{conn.id}/{rel4.release_seq}/{rel4.digest8}/"
        assert requests.get(dl_url, timeout=2.0, allow_redirects=False).status_code == 401
        assert (
            requests.get(
                dl_url,
                headers={"Authorization": "ApiKey wrong-agent-key"},
                timeout=2.0,
                allow_redirects=False,
            ).status_code
            == 401
        )
        trav_url = f"{live_server.url}/ConnectionManager/DecisionRelease/{conn.id}/%2e%2e/4/{rel4.digest8}/"
        assert requests.get(trav_url, timeout=2.0, allow_redirects=False).status_code in (400, 404)

        # 3. Real HTTP archive attacks against agent verification (path traversal, symlink, 1-byte flip, wrong signing key)
        from Common.encryption import decrypt_credential

        priv_pem = decrypt_credential(
            bundle_signer.get_or_create_signing_state().encrypted_private_key
        )
        priv_real = serialization.load_pem_private_key(
            priv_pem.encode("utf-8"), password=None
        )
        assert isinstance(priv_real, Ed25519PrivateKey)
        priv_attacker = Ed25519PrivateKey.generate()
        malicious_payloads = {
            "path_traversal": _build_malicious_tarball(
                priv=priv_real,
                seq=90,
                engine_id=engine_id_2,
                snap_bytes=snap_v2,
                actions_bytes=actions_v1,
                override_member_name=("decisions.json", "../decisions.json"),
            ),
            "symlink_member": _build_malicious_tarball(
                priv=priv_real,
                seq=91,
                engine_id=engine_id_2,
                snap_bytes=snap_v2,
                actions_bytes=actions_v1,
                symlink_member=("decisions.json", "/etc/passwd"),
            ),
            "flipped_byte": _build_malicious_tarball(
                priv=priv_real,
                seq=92,
                engine_id=engine_id_2,
                snap_bytes=snap_v2,
                actions_bytes=actions_v1,
                tamper_member=("decisions.json", b'{"flows":{},"bindings":{"x":1}}'),
            ),
            "wrong_key_sig": _build_malicious_tarball(
                priv=priv_attacker,
                seq=93,
                engine_id=engine_id_2,
                snap_bytes=snap_v2,
                actions_bytes=actions_v1,
            ),
        }

        state_json = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
        pinned_pub_pem = state_json["decision_signing_key"]

        # Serve malicious tarballs from a real HTTP server and run agent CLI verification against them
        served_bytes = {"data": b""}

        class _MaliciousHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = served_bytes["data"]
                self.send_response(200)
                self.send_header("Content-Type", "application/gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        mal_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MaliciousHandler)
        mal_port = mal_srv.server_address[1]
        mal_thread = threading.Thread(target=mal_srv.serve_forever, daemon=True)
        mal_thread.start()
        try:
            for attack_name, payload in malicious_payloads.items():
                served_bytes["data"] = payload
                atk_proc = subprocess.run(
                    [
                        str(AGENT_PYTHON),
                        "-c",
                        (
                            "import os, requests\n"
                            "from pathlib import Path\n"
                            "from logstashagent import agent_state, decision_bundle\n"
                            "agent_state.configure_state_dir(Path(os.environ['LOGSTASH_AGENT_STATE_DIR']))\n"
                            f"tb = Path({str(work_root / f'atk_{attack_name}.tar.gz')!r})\n"
                            f"tb.write_bytes(requests.get('http://127.0.0.1:{mal_port}/bundle.tar.gz', timeout=5).content)\n"
                            f"decision_bundle.verify_and_install_bundle(tb, Path({str(bundles_root)!r}))\n"
                        ),
                    ],
                    cwd=str(AGENT_REPO_ROOT),
                    env=agent_env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                assert atk_proc.returncode != 0, f"Attack {attack_name} unexpectedly succeeded!"
                assert os.readlink(bundles_root / "current") == rel4_target
        finally:
            mal_srv.shutdown()
            mal_srv.server_close()

        # 4. Replayed seq (seq=4 and seq=3) via live poke endpoint & concurrent pokes
        auth_headers = {"Authorization": f"ApiKey {conn.get_agent_inbound_key()}"}
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [
                pool.submit(
                    requests.post,
                    poke_url,
                    json={"release_seq": s},
                    headers=auth_headers,
                    timeout=3.0,
                )
                for s in (4, 3, 4, 3, 4, 3, 4, 3)
            ]
            for fut in futs:
                assert fut.result().status_code == 202
        time.sleep(0.5)
        assert os.readlink(bundles_root / "current") == rel4_target

        # Previous live release keeps routing after all attacks
        _post_event_and_wait(
            http_in_port=http_in_port,
            expected_file=out_dir / "es_logs.ndjson",
            marker="postatk4",
        )

        # --- Scenario G1: Bad-but-signed release (failing conformance vector) ---
        compiled_bad = bundle_compiler.compile_release(
            _make_release_input(
                sink_registry=registry_v2,
                flows=flows_v1,
                bind_to_flow="route_logs",
            )
        )
        bad_conf = json.loads(
            conformance.generate_conformance_json(compiled_bad).decode("utf-8")
        )
        bad_conf["vectors"][0]["expected"]["flow"] = "nonexistent_wrong_flow"
        bad_conf_bytes = json.dumps(
            bad_conf, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        rel5 = release_store.publish_compiled_release(
            compiled_bad,
            conformance_bytes=bad_conf_bytes,
            snapshot_route_bytes=snap_v2,
            actions_bytes=actions_v1,
            notify=False,
        )
        assert rel5.release_seq == 5
        assert poke_decision_release(conn, 5, async_spawn=False) is True

        # Wait for agent check-in to report failure AND revert current symlink back to rel4_target
        _wait_until(
            lambda: (conn.refresh_from_db() or True)
            and conn.decision_release_state == "failed"
            and conn.decision_failed_seq == 5
            and conn.decision_live_seq == 4
            and os.readlink(bundles_root / "current") == rel4_target,
            timeout=15.0,
            interval=0.05,
            desc="LogstashUI shows failed seq=5 and current reverted to seq=4",
        )

        # Seq at or below failed seq (seq=4 and seq=5) must be refused while current is rel4
        assert poke_decision_release(conn, 4, async_spawn=False) is True
        assert poke_decision_release(conn, 5, async_spawn=False) is True
        time.sleep(0.4)
        assert os.readlink(bundles_root / "current") == rel4_target

        # Old release (seq=4) keeps routing
        _post_event_and_wait(
            http_in_port=http_in_port,
            expected_file=out_dir / "es_logs.ndjson",
            marker="afterfail5",
        )

        # --- Scenario G2: Bad-but-signed release (missing sink in pipeline) ---
        sink_missing = contracts.SinkDefinition(
            id="es_missing",
            kind="elasticsearch",
            config={"hosts": ["https://es.example:9200"], "index": "missing-e2e"},
        )
        registry_missing = contracts.SinkRegistry([sink_es_logs, sink_es_audit, sink_missing])
        flows_missing = [
            contracts.FlowDefinition(flow="route_missing", precedence=10, out={"es_missing": "missing-e2e"})
        ]
        rel6 = release_store.publish_release(
            _make_release_input(
                sink_registry=registry_missing,
                flows=flows_missing,
                bind_to_flow="route_missing",
            ),
            snapshot_route_bytes=snap_v2,
            actions_bytes=actions_v1,
            notify=False,
        )
        assert rel6.release_seq == 6
        assert poke_decision_release(conn, 6, async_spawn=False) is True

        _wait_until(
            lambda: (conn.refresh_from_db() or True)
            and conn.decision_release_state == "pending"
            and conn.decision_pending_seq == 6
            and conn.decision_live_seq == 4
            and "es_missing" in (conn.decision_release_error or ""),
            timeout=15.0,
            interval=0.1,
            desc="LogstashUI shows pending seq=6 with missing sink es_missing",
        )
        _post_event_and_wait(
            http_in_port=http_in_port,
            expected_file=out_dir / "es_logs.ndjson",
            marker="afterpending6",
        )

        # --- Scenario F4: Different signing key offered via encrypted check-in channel is refused ---
        attacker_pub_pem = priv_attacker.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("utf-8")
        rot_proc = subprocess.run(
            [
                str(AGENT_PYTHON),
                "-c",
                (
                    "import os, base64, hashlib\n"
                    "from pathlib import Path\n"
                    "from cryptography.fernet import Fernet\n"
                    "from logstashagent import agent_state, decision_bundle\n"
                    "agent_state.configure_state_dir(Path(os.environ['LOGSTASH_AGENT_STATE_DIR']))\n"
                    "st = agent_state.get_state()\n"
                    "raw_key = st['api_key']\n"
                    "fk = base64.urlsafe_b64encode(hashlib.sha256(raw_key.encode()).digest())\n"
                    f"enc = Fernet(fk).encrypt({attacker_pub_pem!r}.encode()).decode()\n"
                    "res = decision_bundle.maybe_pin_signing_key_from_checkin(raw_key, {'decision_signing_key_encrypted': enc})\n"
                    "assert res['mismatch'] is True\n"
                    "assert agent_state.get_state()['decision_signing_key_mismatch'] is True\n"
                ),
            ],
            cwd=str(AGENT_REPO_ROOT),
            env=agent_env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert rot_proc.returncode == 0, rot_proc.stderr
        assert json.loads((state_dir / "state.json").read_text(encoding="utf-8"))["decision_signing_key"] == pinned_pub_pem
    except Exception:
        for fn in sorted(out_dir.glob("*.ndjson")):
            lines = fn.read_text(encoding="utf-8", errors="replace").splitlines()
            print(f"OUT_FILE {fn.name} ({len(lines)} lines) tail:\n" + "\n".join(lines[-5:]), flush=True)
        if agent_proc.poll() is None:
            agent_proc.terminate()
            try:
                agent_proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                agent_proc.kill()
        if agent_proc.stdout:
            print("AGENT_LOGS_TAIL:\n" + agent_proc.stdout.read()[-4000:], flush=True)
        if container_started:
            logs = subprocess.run([rt, "logs", cname], capture_output=True, text=True, timeout=10)
            print("CONTAINER_LOGS_TAIL:\n" + (logs.stdout + logs.stderr)[-4000:], flush=True)
        raise
    finally:
        if agent_proc.poll() is None:
            agent_proc.terminate()
            try:
                agent_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                agent_proc.kill()
        if container_started:
            subprocess.run([rt, "rm", "-f", cname], capture_output=True, timeout=15)
        shutil.rmtree(work_root, ignore_errors=True)
