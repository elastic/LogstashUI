#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Unit tests for PipelineManager.decision_layer core contracts, fingerprinting, AST, Drain, widening, and scrubber."""

from __future__ import annotations

import copy
import inspect
import pytest

from PipelineManager.decision_layer import ast_eval, contracts, fingerprint


@pytest.fixture
def standard_registry():
    return contracts.SinkRegistry(
        [
            contracts.SinkDefinition(id="es_main", kind="elasticsearch"),
            contracts.SinkDefinition(id="s3_std", kind="s3", provider="s3", vault=False),
            contracts.SinkDefinition(id="s3_vault", kind="s3", provider="s3", vault=True),
        ]
    )


# ---------------------------------------------------------------------------
# Task 2: Tracer slice — end-to-end event -> fingerprint -> AST -> flow row
# ---------------------------------------------------------------------------


def test_tracer_end_to_end_event_to_flow_row_without_mutation(standard_registry):
    raw_event = {
        "@timestamp": "2026-12-20T12:00:00Z",
        "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
        "span_id": "00f067aa0ba902b7",
        "host": {"name": "worker-node-42", "ip": "10.0.1.42"},
        "k8s": {"pod": {"name": "checkout-7c9d8f-abcde"}},
        "agent": {"id": "agent-123"},
        "resource": {
            "attributes": {
                "service.name": "checkout-service",
                "k8s.deployment.name": "checkout-deploy",
            }
        },
        "event": {"name": "order.submit"},
        "body": {"text": ""},
        "attributes": {
            "http.status_code": 503,
            "payment.method": "card",
        },
    }
    snapshot = copy.deepcopy(raw_event)

    fp = fingerprint.compute_fingerprint(raw_event, profile_name="otel_native")
    assert fp.source_identity == "checkout-service"
    assert fp.body_kind == "empty"
    assert fp.template_key.startswith("s")
    assert fp.fingerprint_key == f"checkout-service|{fp.fieldset_hash}|{fp.template_key}@v1"

    ops_flow = contracts.compile_flow_row(
        contracts.FlowDefinition(
            flow="ops",
            precedence=10,
            out={"es_main": "logs-ops"},
        ),
        standard_registry,
    )
    archive_flow = contracts.compile_flow_row(
        contracts.FlowDefinition(
            flow="archive_only",
            precedence=20,
            out={"s3_std": "low-priority/"},
        ),
        standard_registry,
    )
    flows = {"ops": ops_flow, "archive_only": archive_flow}
    bindings = [
        {
            "when": {"op": "gte", "field": "attributes.http.status_code", "value": 500},
            "flow": "ops",
        },
        {
            "when": None,
            "flow": "archive_only",
        },
    ]

    winning = ast_eval.resolve_winning_flow(bindings, flows, raw_event)
    assert winning == ops_flow
    assert raw_event == snapshot  # D-09 / D-11: input dict never mutated


# ---------------------------------------------------------------------------
# Task 2: contracts.py — R-08 object_storage, D-01 precedence, D-02 raw_vault, <row_contract>
# ---------------------------------------------------------------------------


def test_contracts_r08_object_storage_provider_union():
    # s3 accepted
    s3_sink = contracts.SinkDefinition(id="s3_arch", kind="object_storage", provider="s3")
    reg = contracts.SinkRegistry([s3_sink])
    assert reg.get("s3_arch") == s3_sink

    # azure rejected explicitly
    with pytest.raises(ValueError, match="azure"):
        contracts.SinkRegistry([contracts.SinkDefinition(id="az_arch", kind="object_storage", provider="azure")])

    with pytest.raises(ValueError, match="azure"):
        contracts.SinkRegistry([contracts.SinkDefinition(id="az_kind", kind="azure")])

    # gcs reserved unless allow_reserved_gcs=True
    with pytest.raises(ValueError, match="gcs"):
        contracts.SinkRegistry([contracts.SinkDefinition(id="gcs_arch", kind="object_storage", provider="gcs")])

    gcs_ok = contracts.SinkDefinition(
        id="gcs_arch", kind="object_storage", provider="gcs", allow_reserved_gcs=True
    )
    reg_gcs = contracts.SinkRegistry([gcs_ok])
    assert reg_gcs.get("gcs_arch") == gcs_ok


def test_contracts_sink_id_rules_and_holding_reserved():
    with pytest.raises(ValueError, match="holding"):
        contracts.SinkRegistry([contracts.SinkDefinition(id="holding", kind="elasticsearch")])

    with pytest.raises(ValueError):
        contracts.SinkRegistry([contracts.SinkDefinition(id="Bad-Sink", kind="elasticsearch")])


def test_contracts_row_contract_accepts_and_rejects_every_rule(standard_registry):
    # Rule: exact row keys and defaults
    valid_std = contracts.compile_flow_row(
        contracts.FlowDefinition(
            flow="access",
            precedence=1,
            out={"es_main": "logs-access", "s3_std": "access/"},
            redact=["attributes.user.email"],
            sample_permille=500,
        ),
        standard_registry,
    )
    assert valid_std == {
        "flow": "access",
        "out": {"es_main": "logs-access", "s3_std": "access/"},
        "archive_payload_mode": "redacted",
        "redact": ["attributes.user.email"],
        "sample_permille": 500,
        "drop": False,
        "shadow": False,
    }

    # Unknown sink rejected
    with pytest.raises(ValueError, match="unknown_sink"):
        contracts.compile_flow_row(
            contracts.FlowDefinition(flow="f1", precedence=1, out={"unknown_sink": "x"}),
            standard_registry,
        )

    # Empty out rejected when not dropping
    with pytest.raises(ValueError):
        contracts.compile_flow_row(
            contracts.FlowDefinition(flow="f2", precedence=2, out={}, drop=False),
            standard_registry,
        )

    # Empty out accepted when drop=True and shadow=False
    dropped = contracts.compile_flow_row(
        contracts.FlowDefinition(flow="noise", precedence=3, out={}, drop=True),
        standard_registry,
    )
    assert dropped["drop"] is True and dropped["out"] == {}

    # Dropping non-shadow row with archive sink accepted, but with ES sink rejected
    drop_with_archive = contracts.compile_flow_row(
        contracts.FlowDefinition(flow="noise_arch", precedence=4, out={"s3_std": "noise/"}, drop=True),
        standard_registry,
    )
    assert drop_with_archive["out"] == {"s3_std": "noise/"}

    with pytest.raises(ValueError, match="archive"):
        contracts.compile_flow_row(
            contracts.FlowDefinition(flow="bad_drop", precedence=5, out={"es_main": "logs-noise"}, drop=True),
            standard_registry,
        )

    # raw_vault rules (D-02): must have trust_tier=="high", non-empty human_approval_id, and exactly one vault sink
    vault_ok = contracts.compile_flow_row(
        contracts.FlowDefinition(
            flow="pci_vault",
            precedence=6,
            out={"s3_vault": "pci-raw/", "es_main": "logs-pci"},
            archive_payload_mode="raw_vault",
            trust_tier="high",
            human_approval_id="APR-2026-001",
            redact=["attributes.card_number"],
        ),
        standard_registry,
    )
    assert vault_ok["archive_payload_mode"] == "raw_vault"

    # raw_vault without trust_tier=="high" rejected
    with pytest.raises(ValueError, match="trust_tier"):
        contracts.compile_flow_row(
            contracts.FlowDefinition(
                flow="bad_vault_tier",
                precedence=7,
                out={"s3_vault": "pci-raw/"},
                archive_payload_mode="raw_vault",
                trust_tier="standard",
                human_approval_id="APR-1",
            ),
            standard_registry,
        )

    # raw_vault without human_approval_id rejected
    with pytest.raises(ValueError, match="human_approval_id"):
        contracts.compile_flow_row(
            contracts.FlowDefinition(
                flow="bad_vault_appr",
                precedence=8,
                out={"s3_vault": "pci-raw/"},
                archive_payload_mode="raw_vault",
                trust_tier="high",
                human_approval_id="   ",
            ),
            standard_registry,
        )

    # raw_vault without a vault sink rejected
    with pytest.raises(ValueError, match="vault"):
        contracts.compile_flow_row(
            contracts.FlowDefinition(
                flow="bad_vault_nosink",
                precedence=9,
                out={"s3_std": "std/"},
                archive_payload_mode="raw_vault",
                trust_tier="high",
                human_approval_id="APR-1",
            ),
            standard_registry,
        )

    # redacted row naming a vault sink rejected
    with pytest.raises(ValueError, match="vault"):
        contracts.compile_flow_row(
            contracts.FlowDefinition(
                flow="bad_redacted_vault",
                precedence=10,
                out={"s3_vault": "pci-raw/"},
                archive_payload_mode="redacted",
            ),
            standard_registry,
        )

    # shadow rules: must name non-vault sink even if drop=True; cannot name vault sink or raw_vault
    shadow_ok = contracts.compile_flow_row(
        contracts.FlowDefinition(
            flow="shadow_drop",
            precedence=11,
            out={"es_main": "logs-shadow"},
            drop=True,
            shadow=True,
        ),
        standard_registry,
    )
    assert shadow_ok["shadow"] is True and shadow_ok["drop"] is True

    with pytest.raises(ValueError, match="shadow"):
        contracts.compile_flow_row(
            contracts.FlowDefinition(
                flow="shadow_empty",
                precedence=12,
                out={},
                drop=True,
                shadow=True,
            ),
            standard_registry,
        )

    with pytest.raises(ValueError, match="vault"):
        contracts.compile_flow_row(
            contracts.FlowDefinition(
                flow="shadow_vault",
                precedence=13,
                out={"s3_vault": "raw/", "es_main": "logs-s"},
                archive_payload_mode="raw_vault",
                trust_tier="high",
                human_approval_id="APR-1",
                shadow=True,
            ),
            standard_registry,
        )


def test_contracts_precedence_and_no_clone_send_to(standard_registry):
    f1 = contracts.FlowDefinition(flow="first", precedence=20, out={"es_main": "logs-1"})
    f2 = contracts.FlowDefinition(flow="second", precedence=10, out={"es_main": "logs-2"})
    ordered = contracts.validate_flows([f1, f2], standard_registry)
    assert [r["flow"] for r in ordered] == ["second", "first"]

    # Duplicate precedence rejected
    f_dup_prec = contracts.FlowDefinition(flow="third", precedence=10, out={"es_main": "logs-3"})
    with pytest.raises(ValueError, match="precedence"):
        contracts.validate_flows([f2, f_dup_prec], standard_registry)

    # clone / send_to fan-out rejected (D-01)
    with pytest.raises(ValueError, match="clone"):
        contracts.compile_flow_row(
            contracts.FlowDefinition(
                flow="fanout",
                precedence=30,
                out={"es_main": "logs-x"},
                actions=[{"type": "clone", "target": "other"}],
            ),
            standard_registry,
        )
    with pytest.raises(ValueError, match="send_to"):
        contracts.compile_flow_row(
            contracts.FlowDefinition(
                flow="fanout2",
                precedence=31,
                out={"es_main": "logs-x"},
                actions=[{"type": "send_to", "target": "other"}],
            ),
            standard_registry,
        )


# ---------------------------------------------------------------------------
# Task 2: fingerprint.py — D-03, D-09, D-10
# ---------------------------------------------------------------------------


def test_fingerprint_source_identity_fallback_and_instance_exclusion():
    # 1. Explicit service.name (ignoring unknown_service*)
    ev1 = {"resource": {"attributes": {"service.name": "payments-api", "k8s.pod.name": "pay-123"}}}
    assert fingerprint.resolve_source_identity(ev1, "otel_native") == "payments-api"

    # 2. unknown_service falls back to otel.scope.name / event.dataset
    ev2 = {
        "resource": {"attributes": {"service.name": "unknown_service:java"}},
        "otel": {"scope": {"name": "com.acme.orders"}},
    }
    assert fingerprint.resolve_source_identity(ev2, "otel_native") == "com.acme.orders"

    # 3. K8s workload controller
    ev3 = {
        "resource": {
            "attributes": {
                "service.name": "unknown_service",
                "k8s.pod.name": "cart-pod-abc123",
                "k8s.deployment.name": "cart-deploy",
            }
        },
        "host": {"name": "ip-10-0-0-5.ec2.internal"},
    }
    assert fingerprint.resolve_source_identity(ev3, "otel_native") == "cart-deploy"

    # 4. process.executable.name / syslog.appname
    ev4 = {"syslog": {"appname": "sshd"}, "host": {"name": "bastion-01"}}
    assert fingerprint.resolve_source_identity(ev4, "syslog") == "sshd"

    # 5. input_tag fallback & IP literal rejection
    ev5 = {
        "resource": {"attributes": {"service.name": "10.20.30.40"}},
        "host": {"name": "node-9"},
        "container": {"id": "deadbeef1234"},
        "input_tag": "otlp-gateway",
    }
    sid5 = fingerprint.resolve_source_identity(ev5, "otel_native")
    assert sid5 == "otlp-gateway"
    assert "10.20.30.40" not in sid5
    assert "node-9" not in sid5
    assert "deadbeef1234" not in sid5


def test_fingerprint_percent_escaping_in_key():
    ev = {"resource": {"attributes": {"service.name": "svc|a%b"}}, "body": {"text": ""}}
    fp = fingerprint.compute_fingerprint(ev, profile_name="otel_native")
    assert fp.fingerprint_key.startswith("svc%7Ca%25b|")


def test_fingerprint_fieldset_hash_deterministic_and_strips_volatile_keys():
    ev_a = {
        "@timestamp": "2026-12-20T00:00:01Z",
        "trace_id": "aaaa",
        "span_id": "1111",
        "host": {"name": "h1"},
        "k8s": {"pod": {"name": "p1"}},
        "agent": {"version": "8.17"},
        "attributes": {"b": 2, "a": {"z": 1, "y": 2}},
    }
    ev_b = {
        "@timestamp": "2026-12-20T23:59:59Z",
        "trace_id": "bbbb",
        "span_id": "2222",
        "host": {"name": "h2", "arch": "arm64"},
        "k8s": {"pod": {"name": "p2", "uid": "u2"}},
        "agent": {"id": "a2"},
        "attributes": {"a": {"y": 99, "z": 100}, "b": 42},
    }
    ev_c = {
        "attributes": {"a": {"y": 1, "z": 2}, "b": 2, "extra": 3},
    }
    h_a = fingerprint.compute_fieldset_hash(ev_a, "otel_native")
    h_b = fingerprint.compute_fieldset_hash(ev_b, "otel_native")
    h_c = fingerprint.compute_fieldset_hash(ev_c, "otel_native")
    assert h_a == h_b
    assert h_a != h_c


def test_fingerprint_unicode_nfc_and_whitespace_folding():
    # Decomposed e + combining acute vs precomposed NFC é, plus NBSP + ideographic space
    s_nfd = "caf\u0065\u0301\u00a0\u3000line\t\nend"
    s_nfc = "caf\u00e9 line end"
    assert fingerprint.normalize_text(s_nfd) == fingerprint.normalize_text(s_nfc) == "caf\u00e9 line end"


def test_fingerprint_structural_synthesis_empty_null_and_dict():
    ev_empty = {"event": {"name": "session.start"}, "body": {"text": "   "}}
    ev_null = {"event": {"name": "session.end"}, "body": None}
    ev_struct_1 = {"body": {"order_id": "o1", "amount": 10}}
    ev_struct_2 = {"body": {"amount": 99, "order_id": "o2"}}
    ev_struct_diff = {"body": {"order_id": "o1", "currency": "USD"}}

    fp_empty = fingerprint.compute_fingerprint(ev_empty, "otel_native")
    fp_null = fingerprint.compute_fingerprint(ev_null, "otel_native")
    fp_s1 = fingerprint.compute_fingerprint(ev_struct_1, "otel_native")
    fp_s2 = fingerprint.compute_fingerprint(ev_struct_2, "otel_native")
    fp_sd = fingerprint.compute_fingerprint(ev_struct_diff, "otel_native")

    assert fp_empty.body_kind == "empty"
    assert fp_null.body_kind == "empty"
    assert fp_empty.template_key != fp_null.template_key
    assert fp_s1.body_kind == "structured"
    assert fp_s1.template_key == fp_s2.template_key
    assert fp_s1.template_key != fp_sd.template_key
    assert all(tok != "" for tok in fp_s1.structural_tokens)


def test_fingerprint_read_only_across_all_profiles():
    for profile, ev in [
        ("otel_native", {"resource": {"attributes": {"service.name": "svc"}}, "body": {"text": "hi"}, "attributes": {"k": "v"}}),
        ("ecs_beats", {"event": {"dataset": "nginx.access"}, "message": "GET /", "labels": {"env": "prod"}}),
        ("syslog", {"syslog": {"appname": "cron"}, "message": "CMD run"}),
    ]:
        snap = copy.deepcopy(ev)
        fp = fingerprint.compute_fingerprint(ev, profile_name=profile)
        assert fp.fingerprint_key
        assert ev == snap


# ---------------------------------------------------------------------------
# Task 2: ast_eval.py — D-13, D-14
# ---------------------------------------------------------------------------


def test_ast_eval_all_operators_and_type_mismatch_false():
    src = inspect.getsource(ast_eval)
    assert "import re" not in src
    assert "eval(" not in src

    event = {
        "attributes": {
            "status": 503,
            "method": "POST",
            "path": "/api/v1/checkout",
            "msg": "caf\u00e9",  # 5 UTF-8 bytes
            "flag": True,
            "bad_num": "ERR",
        }
    }

    assert ast_eval.eval_ast({"op": "eq", "field": "attributes.method", "value": "POST"}, event) is True
    assert ast_eval.eval_ast({"op": "neq", "field": "attributes.method", "value": "GET"}, event) is True
    assert ast_eval.eval_ast({"op": "in", "field": "attributes.method", "values": ["GET", "POST"]}, event) is True
    assert ast_eval.eval_ast({"op": "gt", "field": "attributes.status", "value": 500}, event) is True
    assert ast_eval.eval_ast({"op": "gte", "field": "attributes.status", "value": 503}, event) is True
    assert ast_eval.eval_ast({"op": "lt", "field": "attributes.status", "value": 600}, event) is True
    assert ast_eval.eval_ast({"op": "lte", "field": "attributes.status", "value": 503}, event) is True
    assert ast_eval.eval_ast({"op": "exists", "field": "attributes.status"}, event) is True
    assert ast_eval.eval_ast({"op": "exists", "field": "attributes.missing"}, event) is False
    assert ast_eval.eval_ast({"op": "prefix", "field": "attributes.path", "value": "/api/"}, event) is True
    assert ast_eval.eval_ast({"op": "suffix", "field": "attributes.path", "value": "/checkout"}, event) is True
    assert ast_eval.eval_ast({"op": "contains", "field": "attributes.path", "value": "v1"}, event) is True
    assert ast_eval.eval_ast({"op": "byte_len", "field": "attributes.msg", "gte": 5, "lte": 5}, event) is True
    assert ast_eval.eval_ast({"op": "byte_len", "field": "attributes.msg", "lte": 4}, event) is False

    # Boolean combinators
    assert ast_eval.eval_ast(
        {
            "op": "all",
            "args": [
                {"op": "gte", "field": "attributes.status", "value": 500},
                {"op": "not", "arg": {"op": "eq", "field": "attributes.method", "value": "GET"}},
            ],
        },
        event,
    ) is True
    assert ast_eval.eval_ast(
        {
            "op": "any",
            "args": [
                {"op": "eq", "field": "attributes.method", "value": "DELETE"},
                {"op": "eq", "field": "attributes.method", "value": "POST"},
            ],
        },
        event,
    ) is True

    # D-14: missing fields and type mismatches evaluate to False without raising
    assert ast_eval.eval_ast({"op": "gte", "field": "attributes.bad_num", "value": 500}, event) is False
    assert ast_eval.eval_ast({"op": "eq", "field": "attributes.flag", "value": 1}, event) is False
    assert ast_eval.eval_ast({"op": "gte", "field": "attributes.flag", "value": 1}, event) is False
    assert ast_eval.eval_ast({"op": "neq", "field": "attributes.missing", "value": "x"}, event) is False
    assert ast_eval.eval_ast({"op": "prefix", "field": "attributes.status", "value": "5"}, event) is False

    # Validation rejects non-linear ops
    with pytest.raises(ValueError):
        ast_eval.validate_ast({"op": "regex", "field": "attributes.path", "value": ".*"})


def test_ast_eval_ordered_fallthrough_to_holding_when_all_conditional_fail(standard_registry):
    ops = contracts.compile_flow_row(
        contracts.FlowDefinition(flow="ops", precedence=1, out={"es_main": "logs-ops"}),
        standard_registry,
    )
    bindings = [
        {"when": {"op": "gte", "field": "attributes.status", "value": 500}, "flow": "ops"},
    ]
    assert ast_eval.resolve_winning_flow(bindings, {"ops": ops}, {"attributes": {"status": "ERR"}}) is None
