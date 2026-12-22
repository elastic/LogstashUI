#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Unit tests for Task 1: LogstashUI signing, release store, serving, check-in, and poke."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import tarfile
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from django.db import connections as django_connections
from django.test import Client

from PipelineManager.decision_layer import (
    bundle_compiler,
    bundle_signer,
    contracts,
    drain_engine,
    release_store,
)
from PipelineManager.agent_client import poke_decision_release
from PipelineManager.models import (
    ApiKey,
    Connection,
    DecisionRelease,
    DecisionReleaseState,
    EnrollmentToken,
    Policy,
)


def _sample_release_input() -> bundle_compiler.ReleaseInput:
    registry = contracts.SinkRegistry(
        [
            contracts.SinkDefinition(
                id="es_logs",
                kind="elasticsearch",
                config={"hosts": ["https://es.example:9200"], "index": "logs-app"},
            )
        ]
    )
    flows = [
        contracts.FlowDefinition(
            flow="route_app",
            precedence=10,
            out={"es_logs": "logs-app"},
        )
    ]
    miner = drain_engine.DrainMiner()
    r = miner.add_log_message("user alice logged in from 10.0.0.1")
    miner.add_log_message("user bob logged in from 10.0.0.2")
    tkey = f"t{r['cluster_id']}"
    fp_key = f"app|{'0' * 16}|{tkey}@v1"
    bindings = [bundle_compiler.BindingSpec(fingerprint_key=fp_key, flow="route_app")]
    return bundle_compiler.ReleaseInput(
        flows=flows,
        bindings=bindings,
        sink_registry=registry,
        drain_miner=miner,
        min_support=2,
    )


def _decrypt_from_server(raw_api_key: str, encrypted: str) -> str:
    key = base64.urlsafe_b64encode(hashlib.sha256(raw_api_key.encode("utf-8")).digest())
    return Fernet(key).decrypt(encrypted.encode("utf-8")).decode("utf-8")


@pytest.fixture
def release_dir(tmp_path, settings):
    settings.DECISION_RELEASES_DIR = str(tmp_path / "releases")
    return tmp_path / "releases"


@pytest.fixture
def policy_and_agent(db):
    policy = Policy.objects.create(
        name="Decision Test Policy",
        policy_type=Policy.PolicyType.MANAGED,
        settings_path="/opt/logstash-agent/managed-{instance_id}/settings",
        logs_path="/opt/logstash-agent/managed-{instance_id}/logs",
        binary_path="/usr/share/logstash/bin",
    )
    conn = Connection.objects.create(
        name="agent-1",
        connection_type=Connection.ConnectionType.AGENT,
        host="127.0.0.1",
        agent_id="decision-agent-1",
        is_active=True,
        policy=policy,
        instance_id=1,
        agent_api_port=9551,
        logstash_api_port=9701,
        agent_inbound_key="inbound-key-1",
    )
    raw_key = "agent-api-key-1"
    ApiKey.objects.create(connection=conn, api_key=raw_key)
    return policy, conn, raw_key


@pytest.mark.django_db
def test_signing_key_encrypted_at_rest_and_archive_layout(release_dir):
    rel = release_store.publish_release(_sample_release_input())
    state = DecisionReleaseState.objects.get(pk=1)

    assert state.encrypted_private_key.startswith("gAAAAA")
    assert "BEGIN PRIVATE KEY" not in state.encrypted_private_key
    assert "BEGIN PUBLIC KEY" in state.public_key
    assert state.public_key_sha256 == bundle_signer.public_key_fingerprint(state.public_key)
    assert rel.release_seq == 1

    archive_path = release_store.release_archive_path(rel.release_seq, rel.digest8)
    assert archive_path.is_file()

    with tarfile.open(archive_path, "r:gz") as tf:
        names = sorted(m.name for m in tf.getmembers())
        assert names == sorted(
            [
                "conformance.json",
                "decisions.json",
                "engine/actions.rb",
                "engine/snapshot_route.rb",
                "manifest.json",
                "manifest.sig",
                "masks.json",
                "schema_profiles.json",
                "templates.json",
                "tree.json",
            ]
        )
        manifest_bytes = tf.extractfile("manifest.json").read()
        sig_bytes = tf.extractfile("manifest.sig").read()
        assert bundle_signer.verify_manifest_signature(
            state.public_key, manifest_bytes, sig_bytes
        )
        manifest = json.loads(manifest_bytes.decode("utf-8"))
        assert manifest["format"] == 1
        assert manifest["release_seq"] == 1
        assert "manifest.json" not in manifest["files"]
        assert "manifest.sig" not in manifest["files"]
        assert sorted(manifest["files"].keys()) == sorted(
            [
                "conformance.json",
                "decisions.json",
                "engine/actions.rb",
                "engine/snapshot_route.rb",
                "masks.json",
                "schema_profiles.json",
                "templates.json",
                "tree.json",
            ]
        )
        for member_name, expected_sha in manifest["files"].items():
            actual = hashlib.sha256(tf.extractfile(member_name).read()).hexdigest()
            assert actual == expected_sha


@pytest.mark.django_db(transaction=True)
def test_concurrent_publishes_assign_unique_monotonic_seqs(release_dir):
    bundle_signer.get_or_create_signing_state()
    release_input = _sample_release_input()

    def _worker(_idx):
        try:
            rel = release_store.publish_release(release_input)
            return rel.release_seq
        finally:
            django_connections.close_all()

    with ThreadPoolExecutor(max_workers=6) as pool:
        seqs = list(pool.map(_worker, range(8)))

    assert len(seqs) == 8
    assert len(set(seqs)) == 8
    assert sorted(seqs) == list(range(1, 9))
    state = DecisionReleaseState.objects.get(pk=1)
    assert state.current_release_seq == 8


@pytest.mark.django_db
def test_rollback_resigns_old_files_with_higher_seq(release_dir):
    rel1 = release_store.publish_release(_sample_release_input())

    # Publish release 2 with an additional binding
    ri2 = _sample_release_input()
    miner2 = drain_engine.DrainMiner()
    r1 = miner2.add_log_message("user alice logged in from 10.0.0.1")
    miner2.add_log_message("user bob logged in from 10.0.0.2")
    r2 = miner2.add_log_message("disk usage at 91 percent")
    miner2.add_log_message("disk usage at 92 percent")
    ri2 = bundle_compiler.ReleaseInput(
        flows=ri2.flows,
        bindings=[
            bundle_compiler.BindingSpec(f"app|{'0' * 16}|t{r1['cluster_id']}@v1", "route_app"),
            bundle_compiler.BindingSpec(f"app|{'0' * 16}|t{r2['cluster_id']}@v1", "route_app"),
        ],
        sink_registry=ri2.sink_registry,
        drain_miner=miner2,
        min_support=2,
    )
    rel2 = release_store.publish_release(ri2)
    assert rel2.release_seq == 2

    rel3 = release_store.rollback_release(rel1.release_seq)
    assert rel3.release_seq == 3
    assert rel3.rollback_from_seq == 1

    # Payload hashes match rel1 while manifest seq is 3 and signature verifies
    with tarfile.open(release_store.release_archive_path(1, rel1.digest8), "r:gz") as tf1:
        m1 = json.loads(tf1.extractfile("manifest.json").read().decode("utf-8"))
    with tarfile.open(release_store.release_archive_path(3, rel3.digest8), "r:gz") as tf3:
        m3_bytes = tf3.extractfile("manifest.json").read()
        s3_bytes = tf3.extractfile("manifest.sig").read()
        m3 = json.loads(m3_bytes.decode("utf-8"))
    assert m3["release_seq"] == 3
    assert m3["files"] == m1["files"]
    state = DecisionReleaseState.objects.get(pk=1)
    assert bundle_signer.verify_manifest_signature(state.public_key, m3_bytes, s3_bytes)


@pytest.mark.django_db
def test_d05_second_scan_refuses_pii_and_empty_tokens_before_signing(release_dir):
    compiled = bundle_compiler.compile_release(_sample_release_input())

    # Inject literal email into templates.json
    tampered_templates = json.loads(compiled["templates.json"].decode("utf-8"))
    tampered_templates[0]["tokens"] = ["user", "alice@example.com", "logged", "in"]
    bad_pii = dict(compiled)
    bad_pii["templates.json"] = json.dumps(tampered_templates).encode("utf-8")

    with pytest.raises(release_store.ReleasePublishError, match="D-05"):
        release_store.publish_compiled_release(bad_pii)

    # Inject empty token
    tampered_templates[0]["tokens"] = ["user", "", "logged"]
    bad_empty = dict(compiled)
    bad_empty["templates.json"] = json.dumps(tampered_templates).encode("utf-8")

    with pytest.raises(release_store.ReleasePublishError, match="D-05"):
        release_store.publish_compiled_release(bad_empty)

    assert DecisionRelease.objects.count() == 0
    assert list(release_dir.glob("*.part")) == []


@pytest.mark.django_db
def test_part_file_cleaned_up_on_write_failure(release_dir):
    compiled = bundle_compiler.compile_release(_sample_release_input())
    with patch("PipelineManager.decision_layer.release_store.os.replace", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            release_store.publish_compiled_release(compiled)
    assert list(release_dir.glob("*.part")) == []
    assert list(release_dir.glob("*.tar.gz")) == []


@pytest.mark.django_db
def test_serve_decision_release_auth_and_validation(release_dir, policy_and_agent):
    policy, conn1, raw_key1 = policy_and_agent
    conn2 = Connection.objects.create(
        name="agent-2",
        connection_type=Connection.ConnectionType.AGENT,
        host="127.0.0.2",
        agent_id="decision-agent-2",
        is_active=True,
        policy=policy,
        instance_id=2,
    )
    ApiKey.objects.create(connection=conn2, api_key="agent-api-key-2")

    rel = release_store.publish_release(_sample_release_input())
    url = f"/ConnectionManager/DecisionRelease/{conn1.id}/{rel.release_seq}/{rel.digest8}/"

    c = Client()
    # Unauthenticated -> 401 (must NOT redirect to login)
    r_noauth = c.get(url)
    assert r_noauth.status_code == 401

    # Wrong key -> 401
    r_badkey = c.get(url, HTTP_AUTHORIZATION="ApiKey wrong-key")
    assert r_badkey.status_code == 401

    # Another connection's key -> 401
    r_other = c.get(url, HTTP_AUTHORIZATION="ApiKey agent-api-key-2")
    assert r_other.status_code == 401

    # Bad digest8 -> 404
    r_baddig = c.get(
        f"/ConnectionManager/DecisionRelease/{conn1.id}/{rel.release_seq}/zzzzzzzz/",
        HTTP_AUTHORIZATION=f"ApiKey {raw_key1}",
    )
    assert r_baddig.status_code == 404

    # Valid authenticated download -> 200 streaming exact bytes
    r_ok = c.get(url, HTTP_AUTHORIZATION=f"ApiKey {raw_key1}")
    assert r_ok.status_code == 200
    body = b"".join(r_ok.streaming_content)
    expected = release_store.release_archive_path(rel.release_seq, rel.digest8).read_bytes()
    assert body == expected


@pytest.mark.django_db
def test_enroll_and_checkin_key_pinning_and_mismatch(release_dir, policy_and_agent):
    policy, conn, raw_key = policy_and_agent
    rel = release_store.publish_release(_sample_release_input())
    state = DecisionReleaseState.objects.get(pk=1)

    c = Client()
    # 1. Enroll returns decision_signing_key in the clear next to api_key
    tok = EnrollmentToken.objects.create(policy=policy, name="tok1", token="tok-secret-123")
    encoded_tok = base64.b64encode(json.dumps({"enrollment_token": "tok-secret-123"}).encode()).decode()
    r_enroll = c.post(
        "/ConnectionManager/Enroll/",
        data=json.dumps(
            {
                "enrollment_token": encoded_tok,
                "host": "127.0.0.1",
                "agent_id": "enrolled-decision-agent",
            }
        ),
        content_type="application/json",
    )
    assert r_enroll.status_code == 200
    enroll_json = r_enroll.json()
    assert enroll_json["decision_signing_key"] == state.public_key
    assert enroll_json["decision_signing_key_sha256"] == state.public_key_sha256
    assert enroll_json["target_decision_release_seq"] == rel.release_seq

    # 2. Check-in with NO pinned key fingerprint -> sends encrypted signing key
    r1 = c.post(
        "/ConnectionManager/CheckIn/",
        data=json.dumps(
            {
                "connection_id": conn.id,
                "revision_number": policy.current_revision_number,
                "status_blob": {},
                "decision_release": {"state": "no_release"},
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"ApiKey {raw_key}",
    )
    assert r1.status_code == 200
    j1 = r1.json()
    assert j1["target_decision_release_seq"] == rel.release_seq
    assert "decision_signing_key_encrypted" in j1
    assert state.public_key not in j1["decision_signing_key_encrypted"]
    assert _decrypt_from_server(raw_key, j1["decision_signing_key_encrypted"]) == state.public_key

    # 3. Check-in with MATCHING pinned key fingerprint -> does NOT resend signing key, stores status
    r2 = c.post(
        "/ConnectionManager/CheckIn/",
        data=json.dumps(
            {
                "connection_id": conn.id,
                "revision_number": policy.current_revision_number,
                "status_blob": {},
                "decision_release": {
                    "state": "live",
                    "live_seq": rel.release_seq,
                    "signing_key_sha256": state.public_key_sha256,
                },
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"ApiKey {raw_key}",
    )
    assert r2.status_code == 200
    j2 = r2.json()
    assert "decision_signing_key_encrypted" not in j2
    conn.refresh_from_db()
    assert conn.decision_release_state == "live"
    assert conn.decision_live_seq == rel.release_seq
    assert conn.decision_signing_key_sha256 == state.public_key_sha256
    assert conn.decision_signing_key_mismatch is False

    # 4. Check-in with DIFFERENT pinned key fingerprint -> records mismatch, does NOT resend
    other_fp = "f" * 64
    r3 = c.post(
        "/ConnectionManager/CheckIn/",
        data=json.dumps(
            {
                "connection_id": conn.id,
                "revision_number": policy.current_revision_number,
                "status_blob": {},
                "decision_release": {
                    "state": "live",
                    "live_seq": 99,
                    "signing_key_sha256": other_fp,
                },
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"ApiKey {raw_key}",
    )
    assert r3.status_code == 200
    j3 = r3.json()
    assert "decision_signing_key_encrypted" not in j3
    conn.refresh_from_db()
    assert conn.decision_signing_key_mismatch is True
    assert "re-enroll" in conn.decision_signing_key_mismatch_message.lower()


@pytest.mark.django_db
def test_poke_decision_release_sends_only_seq_and_ignores_failures(policy_and_agent, settings):
    settings.LOGSTASHUI_INSECURE_HTTP = True
    _policy, conn, _raw_key = policy_and_agent

    captured = {}

    class _Resp:
        status_code = 202

    def _fake_post(url, json=None, headers=None, timeout=None, verify=None):
        captured["url"] = url
        captured["json"] = json
        captured["headers"] = headers
        captured["timeout"] = timeout
        return _Resp()

    with patch("requests.post", side_effect=_fake_post):
        ok = poke_decision_release(conn, 42, async_spawn=False)
    assert ok is True
    assert captured["url"].endswith("/_logstash/decision-release/poke")
    assert captured["json"] == {"release_seq": 42}
    assert captured["headers"] == {"Authorization": "ApiKey inbound-key-1"}
    assert captured["timeout"] <= 5.0

    # Failed poke does not raise
    with patch("requests.post", side_effect=OSError("connection refused")):
        ok_fail = poke_decision_release(conn, 42, async_spawn=False)
    assert ok_fail is False


@pytest.mark.django_db
@pytest.mark.parametrize("fail_point", ["sign", "archive", "row"])
def test_failed_publish_after_claim_keeps_previous_release_served(release_dir, fail_point):
    rel1 = release_store.publish_release(_sample_release_input())
    assert rel1.release_seq == 1

    ri2 = _sample_release_input()
    target = {
        "sign": ("PipelineManager.decision_layer.release_store.bundle_signer.sign_manifest_bytes", {}),
        "archive": ("PipelineManager.decision_layer.release_store._write_archive_atomically", {}),
        "row": ("PipelineManager.models.DecisionRelease.objects.create", {}),
    }[fail_point]
    with patch(target[0], side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError, match="boom"):
            release_store.publish_release(ri2)

    state = DecisionReleaseState.objects.get(pk=1)
    # The served seq must still name a release whose row and archive exist.
    assert state.current_release_seq == 1
    assert state.current_digest8 == rel1.digest8
    served = DecisionRelease.objects.get(release_seq=state.current_release_seq)
    assert (release_dir / served.archive_filename).is_file()
    assert DecisionRelease.objects.filter(release_seq__gt=1).count() == 0

    # A later successful publish still succeeds, strictly above anything ever claimed.
    rel_next = release_store.publish_release(_sample_release_input())
    assert rel_next.release_seq > 1
    state.refresh_from_db()
    assert state.current_release_seq == rel_next.release_seq
    assert (release_dir / rel_next.archive_filename).is_file()


@pytest.mark.django_db
def test_overtaken_publish_does_not_poke_agents_toward_older_seq(release_dir):
    """Fix review 2026-12-21: a publish overtaken by a higher seq is stored but never served,
    so agents must not be poked toward it (their watermark would refuse it)."""
    release_store.publish_release(_sample_release_input())
    real_create = DecisionRelease.objects.create

    def _create_after_a_faster_publish(*args, **kwargs):
        # A concurrent publish claimed and served a higher seq while this one was in flight.
        DecisionReleaseState.objects.filter(pk=1).update(current_release_seq=50)
        return real_create(*args, **kwargs)

    with patch("PipelineManager.decision_layer.release_store.notify_agents_of_release") as poke, \
            patch("PipelineManager.models.DecisionRelease.objects.create", side_effect=_create_after_a_faster_publish):
        rel = release_store.publish_release(_sample_release_input(), notify=True)
    assert rel.release_seq < 50
    assert DecisionReleaseState.objects.get(pk=1).current_release_seq == 50
    poke.assert_not_called()

    with patch("PipelineManager.decision_layer.release_store.notify_agents_of_release") as poke2:
        rel_hi = release_store.publish_release(_sample_release_input(), notify=True)
    poke2.assert_called_once_with(rel_hi.release_seq)
