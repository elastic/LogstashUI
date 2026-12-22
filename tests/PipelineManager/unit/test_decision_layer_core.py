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


# ---------------------------------------------------------------------------
# Task 3: drain_engine.py, widening.py, scrubber.py — D-04, D-05, D-11, D-15, PRIV-01
# ---------------------------------------------------------------------------


def test_decision_layer_has_zero_jsonpickle_or_drain3_runtime_imports():
    import ast
    from pathlib import Path
    import PipelineManager.decision_layer as dl_pkg

    pkg_dir = Path(dl_pkg.__file__).parent
    for py_file in pkg_dir.glob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        assert "jsonpickle" not in text, f"jsonpickle referenced in {py_file.name}"
        tree = ast.parse(text, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(("jsonpickle", "drain3")), (
                        f"forbidden import {alias.name} in {py_file.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(("jsonpickle", "drain3")), (
                    f"forbidden from-import {node.module} in {py_file.name}"
                )


def test_drain_engine_masking_non_mutation_and_empty_token_guard():
    from PipelineManager.decision_layer import drain_engine

    # Spike 003 empty-token regression: consecutive/leading/trailing whitespace + Unicode spaces
    # and pure-mask tokens must never produce an empty token or match an empty token.
    sample = "\u00a0  10.1.2.3\u3000GET   /api/v1/items/42  \t\n"
    masked = drain_engine.mask_message(sample)
    tokens = masked.split()
    assert tokens == ["<IP>", "GET", "<PATH>/<NUM>"]
    assert all(tok != "" for tok in tokens)

    # Empty / whitespace-only message yields zero tokens (never [""])
    assert drain_engine.mask_message("   \u00a0\t ") == ""
    assert drain_engine.tokenize_masked("") == []

    # Spike 003 tmpl_regex empty-token regression: pure-mask template must NOT match empty string
    # or swallow whitespace across tokens.
    rx = drain_engine.compile_template_regex(["<*>", "GET", "<PATH>"])
    assert rx.match("10.1.2.3 GET /api/v1/items") is not None
    assert rx.match(" GET /api/v1/items") is None
    assert rx.match("  GET /api/v1/items") is None
    assert rx.match("a b GET /api/v1/items") is None

    # Guard rejects empty tokens in templates, masks, or tree children
    with pytest.raises(ValueError, match="empty"):
        drain_engine.validate_non_empty_tokens(["GET", "", "/health"])

    with pytest.raises(ValueError, match="empty"):
        drain_engine.TreeMatcher(
            templates=[{"id": 1, "tokens": ["GET", ""]}],
            tree={"2": {"ids": [], "children": {"GET": [1]}}},
        )

    with pytest.raises(ValueError, match="empty"):
        drain_engine.TreeMatcher(
            templates=[{"id": 1, "tokens": ["GET", "ok"]}],
            tree={"2": {"ids": [], "children": {"": [1]}}},
        )


def test_drain_engine_mines_exports_json_and_matches_deterministically():
    from PipelineManager.decision_layer import drain_engine

    miner = drain_engine.DrainMiner(sim_th=0.5, depth=4, max_children=100, masking_enabled=True)
    r1 = miner.add_log_message("User 101 logged in from 10.0.0.1")
    r2 = miner.add_log_message("User 202 logged in from 10.0.0.2")
    assert r1["change_type"] == "cluster_created"
    assert r2["change_type"] == "none"  # numeric + IP pre-masked to identical tokens

    r3 = miner.add_log_message("Checkout failed for alice in region us-east")
    r4 = miner.add_log_message("Checkout failed for bob in region eu-west")
    assert r3["change_type"] == "cluster_created"
    assert r4["change_type"] == "cluster_template_changed"
    assert r4["template_tokens"] == ("Checkout", "failed", "for", "<*>", "in", "region", "<*>")

    # Stdlib JSON round-trip without jsonpickle
    raw_json = miner.to_json()
    restored = drain_engine.DrainMiner.from_json(raw_json)
    m_hit = restored.match("Checkout failed for carol in region ap-south")
    assert m_hit is not None
    assert m_hit.cluster_id == r3["cluster_id"]

    matcher = drain_engine.TreeMatcher(restored.export_templates(), restored.export_tree())
    assert matcher.match(drain_engine.mask_message("User 999 logged in from 192.168.1.5")) == r1["cluster_id"]


def test_widening_r10_intra_window_dedup_and_pinning_lifecycle():
    from PipelineManager.decision_layer import widening

    tracker = widening.WideningTracker(max_wildcard_ratio=0.5, max_wildcard_delta=0.25)

    # Initial v1 registration
    tracker.register_template("t1", ("GET", "/orders", "status", "200"))

    # Spike 001 R10 regression: multiple widening transitions for the same (fingerprint, window_id)
    # must count ONCE for that window, not overcount every intra-window transition.
    fp_key = "checkout|abc123|t1"
    ev1 = tracker.record_widening(
        fingerprint_base=fp_key,
        template_key="t1",
        old_tokens=("GET", "/orders", "status", "200"),
        new_tokens=("GET", "/orders", "status", "<*>"),
        window_id="2026-12-20T12",
        flow_trust_tier="standard",
        flow_drop=False,
        flow_sample_permille=1000,
        absorbed_flows=[],
    )
    assert ev1.auto_carried is True
    assert ev1.active_version == 2

    ev2 = tracker.record_widening(
        fingerprint_base=fp_key,
        template_key="t1",
        old_tokens=("GET", "/orders", "status", "<*>"),
        new_tokens=("GET", "/orders", "<*>", "<*>"),
        window_id="2026-12-20T12",
        flow_trust_tier="standard",
        flow_drop=False,
        flow_sample_permille=1000,
        absorbed_flows=[],
    )
    # Ratio is 2/4 = 0.50 (<= 0.50) and delta is 0.25 (<= 0.25), benign tail-slot -> auto-carried
    assert ev2.auto_carried is True
    assert tracker.count_window_decision_events("2026-12-20T12") == 1
    assert tracker.total_distinct_window_events() == 1

    # Different window increments distinct window count
    tracker.record_widening(
        fingerprint_base=fp_key,
        template_key="t1",
        old_tokens=("GET", "/orders", "<*>", "<*>"),
        new_tokens=("GET", "<*>", "<*>", "<*>"),
        window_id="2026-12-20T13",
        flow_trust_tier="standard",
        flow_drop=False,
        flow_sample_permille=1000,
        absorbed_flows=[],
    )
    # Ratio 0.75 > 0.5 -> pinned at v3 while v4 awaits approval
    active_key, active_ver, active_tokens = tracker.get_active_template("t1")
    assert active_ver == 3
    assert active_tokens == ("GET", "/orders", "<*>", "<*>")
    assert tracker.is_awaiting_approval("t1") is True
    assert tracker.count_window_decision_events("2026-12-20T13") == 1
    assert tracker.total_distinct_window_events() == 2

    # High-trust / drop / sample flows pin v1 even on tail-slot widening
    tracker.register_template("t2", ("Auth", "ok", "for", "userA", "role", "admin"))
    ev_high = tracker.record_widening(
        fingerprint_base="auth|def|t2",
        template_key="t2",
        old_tokens=("Auth", "ok", "for", "userA", "role", "admin"),
        new_tokens=("Auth", "ok", "for", "<*>", "role", "admin"),
        window_id="2026-12-20T12",
        flow_trust_tier="high",
        flow_drop=False,
        flow_sample_permille=1000,
        absorbed_flows=[],
    )
    assert ev_high.auto_carried is False
    assert ev_high.active_version == 1
    assert ev_high.pending_version == 2

    # Token-0 generalization to <*> always pins active version
    tracker.register_template("t3", ("Alpha", "job", "finished", "fast", "clean", "now"))
    ev_head = tracker.record_widening(
        fingerprint_base="worker|ghi|t3",
        template_key="t3",
        old_tokens=("Alpha", "job", "finished", "fast", "clean", "now"),
        new_tokens=("<*>", "job", "finished", "fast", "clean", "now"),
        window_id="2026-12-20T12",
        flow_trust_tier="standard",
        flow_drop=False,
        flow_sample_permille=1000,
        absorbed_flows=[],
    )
    assert ev_head.auto_carried is False
    assert tracker.get_active_template("t3")[1] == 1

    # Explicit human approval promotes pending version
    tracker.approve_widening("t3")
    assert tracker.get_active_template("t3")[1] == 2
    assert tracker.is_awaiting_approval("t3") is False


def test_scrubber_promotes_pii_rebuckets_token0_and_withholds_unpinned_singletons():
    from PipelineManager.decision_layer import drain_engine, scrubber

    templates = [
        {"id": 1, "version": 1, "tokens": ["alice.smith@example.com", "logged", "in"], "size": 5},
        {"id": 2, "version": 1, "tokens": ["Card", "4532015112830366", "charged"], "size": 4},
        {"id": 3, "version": 1, "tokens": ["Token", "sk_live_99aBcDeFgHiJkLmN", "accepted"], "size": 3},
        {"id": 4, "version": 1, "tokens": ["Peer", "192.168.10.20", "connected"], "size": 3},
        {"id": 5, "version": 1, "tokens": ["Secret", "xK9mP2vQ8nL4zR7wT5yB1cD", "rotated"], "size": 3},
        {"id": 6, "version": 1, "tokens": ["Rare", "singleton", "event"], "size": 1},
        {"id": 7, "version": 1, "tokens": ["Pinned", "singleton", "event"], "size": 1, "pinned": True},
    ]
    tree = {
        "3": {
            "ids": [],
            "children": {
                "alice.smith@example.com": [1],
                "Card": [2],
                "Token": [3],
                "Peer": [4],
                "Secret": [5],
                "Rare": [6],
                "Pinned": [7],
            },
        }
    }

    result = scrubber.scrub_bundle_templates(templates, tree, min_support=2)
    by_id = {t["id"]: t for t in result.templates}

    # PII/PAN/secret/IP/high-entropy literals promoted to <*>
    assert by_id[1]["tokens"] == ["<*>", "logged", "in"]
    assert by_id[2]["tokens"] == ["Card", "<*>", "charged"]
    assert by_id[3]["tokens"] == ["Token", "<*>", "accepted"]
    assert by_id[4]["tokens"] == ["Peer", "<*>", "connected"]
    assert by_id[5]["tokens"] == ["Secret", "<*>", "rotated"]

    # Singleton withheld unless pinned=True
    assert 6 not in by_id
    assert 6 in result.withheld_ids
    assert 7 in by_id

    # Token-0 PII promotion re-bucketed tree.json under "<*>" and removed stale literal bucket
    children_3 = result.tree["3"]["children"]
    assert "alice.smith@example.com" not in children_3
    assert "Rare" not in children_3
    assert 1 in children_3["<*>"]

    # Zero empty tokens anywhere and conformance check passes against re-bucketed tree
    matcher = drain_engine.TreeMatcher(result.templates, result.tree)
    assert matcher.match("bob@other.org logged in") == 1
    assert matcher.match("Card 0000 charged") == 2
    assert matcher.match("Rare singleton event") is None
    assert matcher.match("Pinned singleton event") == 7



# ---------------------------------------------------------------------------
# I4: scrubber classifier coverage (review findings) + known-safe identifiers
# ---------------------------------------------------------------------------

_JWT_HEADER = "eyJhbGciOiJIUzI1NiJ9"
_JWT_PAYLOAD = "eyJzdWIiOiIxMjM0NTY3ODkwIn0"

_PII_PROBES = [
    f"{_JWT_HEADER}.{_JWT_PAYLOAD}.sig",
    f"{_JWT_HEADER}.{_JWT_PAYLOAD}.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
    "host=10.0.0.5",
    "src=10.0.0.5:443",
    "[2001:db8::1]:8080",
    "2001:db8::1",
    "john.doe@localhost",
    "user%40example.com",
    "abcdefghABCDEFGHijklmnopQRSTUVWX",
    "deadbeefdeadbeefdeadbeefdeadbeef",
]
_SECRET_KEYS = [
    "password", "passwd", "pwd", "pass", "secret", "token", "api_key", "api-key",
    "apikey", "x-api-key", "auth", "authorization", "credential", "private_key",
    "access_key", "session",
]
_SAFE_IDENTIFIERS = [
    "NullPointerException",
    "AbstractSingletonProxyFactoryBean",
    "ServiceAccountTokenControllerManager",
    "DefaultAuthenticationEventPublisher",
    "org.apache.logging.log4j.core.Appender",
    "kube-system-controller-manager-node",
    "kubernetes-dashboard-metrics-scraper",
    "password", "pass", "token", "session", "auth", "authorization",
    "password=<*>", "token:<*>", "api_key=<*>", "token=", "password:",
    "status=200", "level=info", "duration=15ms", "@timestamp", "user@",
    "12:30:45", "std::string", "::", "v1.2.3", "<*>", "<IP>", "<UUID>",
    "ReconcilerLoopWorkerThreadPoolExecutor",
    "com-example-service-handler-factory",
]


@pytest.mark.parametrize("token", _PII_PROBES)
def test_scrubber_classifies_review_probes(token):
    from PipelineManager.decision_layer import scrubber

    assert scrubber.classify_literal_pii(token) is not None, token


@pytest.mark.parametrize("sep", ["=", ":"])
@pytest.mark.parametrize("key", _SECRET_KEYS)
def test_scrubber_classifies_secret_named_key_value(key, sep):
    from PipelineManager.decision_layer import scrubber

    assert scrubber.classify_literal_pii(f"{key}{sep}hunter2xyz") is not None
    assert scrubber.classify_literal_pii(f"{key.upper()}{sep}hunter2xyz") is not None
    assert scrubber.classify_literal_pii(f"{key}{sep}<*>") is None


@pytest.mark.parametrize("token", _SAFE_IDENTIFIERS)
def test_scrubber_known_safe_identifiers_stay_unclassified(token):
    from PipelineManager.decision_layer import scrubber

    assert scrubber.classify_literal_pii(token) is None, token


def test_scrubber_promotes_review_probes_in_bundle():
    from PipelineManager.decision_layer import scrubber

    toks = [f"{_JWT_HEADER}.{_JWT_PAYLOAD}.sig", "host=10.0.0.5", "deadbeefdeadbeefdeadbeefdeadbeef"]
    templates = [{"id": 1, "version": 1, "tokens": ["Conn", *toks, "ok"], "size": 5}]
    tree = {"5": {"ids": [], "children": {"Conn": [1]}}}
    res = scrubber.scrub_bundle_templates(templates, tree, min_support=2)
    assert res.templates[0]["tokens"] == ["Conn", "<*>", "<*>", "<*>", "ok"]


# ---------------------------------------------------------------------------
# I10: widening must not auto-carry through redact/raw_vault flows or absorbed events
# ---------------------------------------------------------------------------

def _benign_widen(tracker, key="t1", **kw):
    tracker.register_template(key, ("GET", "/orders", "status", "200"))
    return tracker.record_widening(
        fingerprint_base=f"svc|abc|{key}",
        template_key=key,
        old_tokens=("GET", "/orders", "status", "200"),
        new_tokens=("GET", "/orders", "status", "<*>"),
        window_id="w1",
        **{"absorbed_flows": [], **kw},
    )


def test_widening_baseline_benign_still_auto_carries():
    from PipelineManager.decision_layer import widening

    ev = _benign_widen(widening.WideningTracker(), flow_name="f_a", absorbed_flows=())
    assert ev.auto_carried is True


@pytest.mark.parametrize(
    "kw,reason",
    [
        ({"flow_redact": True}, "redacting_flow"),
        ({"flow_archive_payload_mode": "raw_vault"}, "raw_vault_flow"),
    ],
)
def test_widening_never_auto_carries_redact_or_raw_vault_flow(kw, reason):
    from PipelineManager.decision_layer import widening

    ev = _benign_widen(widening.WideningTracker(), flow_name="f_a", **kw)
    assert ev.auto_carried is False
    assert reason in ev.reasons
    assert ev.active_version == 1 and ev.pending_version == 2


def test_widening_absorbing_other_flow_events_forces_redecision():
    from PipelineManager.decision_layer import widening

    ev = _benign_widen(widening.WideningTracker(), flow_name="f_a", absorbed_flows=("f_b",))
    assert ev.auto_carried is False
    assert "absorbs_other_flow_events" in ev.reasons
    # unbound (None) absorbed events also count as a different flow
    ev2 = _benign_widen(widening.WideningTracker(), flow_name="f_a", absorbed_flows=(None,))
    assert ev2.auto_carried is False


def test_widening_absorbing_same_flow_events_on_nondestructive_flow_auto_carries():
    from PipelineManager.decision_layer import widening

    ev = _benign_widen(widening.WideningTracker(), flow_name="f_a", absorbed_flows=("f_a", "f_a"))
    assert ev.auto_carried is True


@pytest.mark.parametrize(
    "kw",
    [{"flow_drop": True}, {"flow_sample_permille": 100}, {"flow_redact": True},
     {"flow_archive_payload_mode": "raw_vault"}],
)
def test_widening_destructive_flow_absorbing_any_events_forces_redecision(kw):
    from PipelineManager.decision_layer import widening

    ev = _benign_widen(widening.WideningTracker(), flow_name="f_a", absorbed_flows=("f_a",), **kw)
    assert ev.auto_carried is False
    assert "destructive_flow_absorbs_events" in ev.reasons


def test_widening_with_unknown_absorbed_set_is_never_auto_carried():
    """Fail closed: a caller that omits absorbed_flows gets a re-decision (fix review, 2026-12-21)."""
    from PipelineManager.decision_layer import widening

    tracker = widening.WideningTracker(max_wildcard_ratio=0.5, max_wildcard_delta=0.25)
    tracker.register_template("t9", ("GET", "/orders", "status", "200"))
    dec = tracker.record_widening(
        fingerprint_base="svc|abc|t9",
        template_key="t9",
        old_tokens=("GET", "/orders", "status", "200"),
        new_tokens=("GET", "/orders", "status", "<*>"),
        window_id="w1",
    )
    assert dec.auto_carried is False


def test_scrubber_package_spec_is_not_an_email():
    from PipelineManager.decision_layer import scrubber

    assert scrubber.classify_literal_pii("react@18.2.0") is None
    assert scrubber.classify_literal_pii("john.doe@localhost") is not None
    assert scrubber.classify_literal_pii("lodash@4.17.21") is None
    # A user at an IP still carries the IP (fix review of F8).
    for tok in ("root@10.0.0.5", "admin@192.168.1.1:22", "svc@[2001:db8::1]"):
        assert scrubber.classify_literal_pii(tok) is not None, tok


@pytest.mark.parametrize("bad", [".", "a..b", "[a][b", "a.[b]", "a.", ".a", "[]"])
def test_flow_redact_path_must_be_a_valid_reference(standard_registry, bad):
    """Fix review 2026-12-21: a malformed redact path would make the engine's removal raise."""
    with pytest.raises(ValueError, match="dotted path"):
        contracts.compile_flow_row(
            contracts.FlowDefinition(flow="r", precedence=1, out={"es_main": "logs-r"}, redact=[bad]),
            standard_registry,
        )


def test_flow_redact_path_accepts_dotted_and_bracketed(standard_registry):
    row = contracts.compile_flow_row(
        contracts.FlowDefinition(flow="r", precedence=1, out={"es_main": "logs-r"},
                                 redact=["attributes.user.email", "[a][b]", "attributes.list.0"]),
        standard_registry,
    )
    assert row["redact"] == ["attributes.user.email", "[a][b]", "attributes.list.0"]
