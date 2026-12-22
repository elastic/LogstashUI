#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Unit and corpus tests for deterministic release compilation and pure-Python evaluation (Task 5)."""

from __future__ import annotations

import copy
import importlib.util
import json
import os
from pathlib import Path

import pytest

from PipelineManager.decision_layer import contracts, drain_engine, fingerprint, widening

_CORPUS_SUBDIR = "spike-002-release"


def _load_spike_004_release_module():
    repo_root = Path(__file__).resolve().parents[3]
    release_py = repo_root / ".planning" / "spikes" / "004-routing-hot-reload" / "release.py"
    assert release_py.is_file(), f"Missing spike 004 release.py at {release_py}"
    spec = importlib.util.spec_from_file_location("spike_004_release", release_py)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _require_corpus_dir() -> Path:
    base = Path(
        os.environ.get(
            "DECISION_LAYER_CORPUS",
            os.path.expanduser("~/.local/share/logstashui-decision-layer"),
        )
    )
    corpus_dir = base / _CORPUS_SUBDIR
    assert corpus_dir.is_dir(), f"Missing corpus directory: {corpus_dir}"
    return corpus_dir


@pytest.fixture
def standard_registry():
    return contracts.SinkRegistry(
        [
            contracts.SinkDefinition(id="es_main", kind="elasticsearch"),
            contracts.SinkDefinition(id="s3_std", kind="s3", provider="s3", vault=False),
            contracts.SinkDefinition(id="s3_vault", kind="s3", provider="s3", vault=True),
        ]
    )


def _sample_flows():
    return [
        contracts.FlowDefinition(
            flow="crit_ops",
            precedence=10,
            out={"es_main": "logs-crit"},
            trust_tier="standard",
        ),
        contracts.FlowDefinition(
            flow="ops_default",
            precedence=50,
            out={"es_main": "logs-ops", "s3_std": "ops"},
            trust_tier="standard",
        ),
        contracts.FlowDefinition(
            flow="audit_drop",
            precedence=90,
            out={},
            drop=True,
            trust_tier="high",
        ),
    ]


def test_compile_release_is_deterministic_and_matches_contract(standard_registry):
    from PipelineManager.decision_layer import bundle_compiler

    miner = drain_engine.DrainMiner(sim_th=0.5, depth=4, max_children=100, masking_enabled=True)
    for _ in range(3):
        miner.add_log_message("Order 101 completed for user bob")
        miner.add_log_message("Order 202 completed for user carol")

    ev = {"service": {"name": "checkout"}, "body": {"text": "Order 101 completed for user bob"}, "attributes": {"env": "prod"}}
    fp = fingerprint.compute_fingerprint(ev)
    fp_key = fingerprint.format_fingerprint_key(fp.source_identity, fp.fieldset_hash, "t1", 1)

    bindings_a = [
        bundle_compiler.BindingSpec(
            fingerprint_key=fp_key,
            when=None,
            flow="ops_default",
        ),
        bundle_compiler.BindingSpec(
            fingerprint_key=fp_key,
            when={"op": "eq", "field": "attributes.env", "value": "prod"},
            flow="crit_ops",
        ),
    ]
    bindings_b = list(reversed(bindings_a))

    ri_a = bundle_compiler.ReleaseInput(
        flows=_sample_flows(),
        bindings=bindings_a,
        sink_registry=standard_registry,
        drain_miner=miner,
        min_support=2,
    )
    ri_b = bundle_compiler.ReleaseInput(
        flows=list(reversed(_sample_flows())),
        bindings=bindings_b,
        sink_registry=standard_registry,
        drain_miner=miner,
        min_support=2,
    )

    files_a = bundle_compiler.compile_release(ri_a)
    files_b = bundle_compiler.compile_release(ri_b)

    assert set(files_a.keys()) == {
        "decisions.json",
        "templates.json",
        "tree.json",
        "masks.json",
        "schema_profiles.json",
    }
    assert files_a == files_b

    decisions = json.loads(files_a["decisions.json"].decode("utf-8"))
    assert set(decisions.keys()) == {"flows", "bindings"}
    assert set(decisions["flows"].keys()) == {"crit_ops", "ops_default", "audit_drop"}
    # Bindings sorted by flow precedence (10 crit_ops before 50 ops_default)
    assert [b["flow"] for b in decisions["bindings"][fp_key]] == ["crit_ops", "ops_default"]

    templates = json.loads(files_a["templates.json"].decode("utf-8"))
    assert templates == [{"key": "t1", "version": 1, "tokens": ["Order", "<NUM>", "completed", "for", "user", "<*>"]}]

    masks = json.loads(files_a["masks.json"].decode("utf-8"))
    assert masks["whitespace"] == drain_engine.WHITESPACE_CLASS
    assert isinstance(masks["rules"], list) and len(masks["rules"]) > 0

    profiles = json.loads(files_a["schema_profiles.json"].decode("utf-8"))
    assert "otel_native" in profiles
    assert "position_fields" in profiles["otel_native"]


def test_compile_release_validates_flows_against_registry(standard_registry):
    from PipelineManager.decision_layer import bundle_compiler

    bad_flows = [
        contracts.FlowDefinition(
            flow="bad_vault",
            precedence=1,
            out={"s3_std": "raw"},
            archive_payload_mode="raw_vault",
            trust_tier="standard",
            human_approval_id="",
        )
    ]
    ri = bundle_compiler.ReleaseInput(
        flows=bad_flows,
        bindings=[],
        sink_registry=standard_registry,
        templates=[],
        tree={},
    )
    with pytest.raises(ValueError, match="raw_vault"):
        bundle_compiler.compile_release(ri)


def test_compile_release_keeps_pinned_v1_and_rewrites_auto_carried_v2(standard_registry):
    from PipelineManager.decision_layer import bundle_compiler

    tracker = widening.WideningTracker(max_wildcard_ratio=0.5, max_wildcard_delta=0.25)
    # t1 has risky head-token widening -> v1 pinned, v2 awaiting approval
    d1 = tracker.record_widening(
        fingerprint_base="svc|h1|t1",
        template_key="t1",
        old_tokens=["auth", "login", "succeeded"],
        new_tokens=["<*>", "login", "succeeded"],
        window_id="w1",
        absorbed_flows=[],
    )
    assert d1.active_version == 1 and d1.pending_version == 2

    # t2 has benign tail widening -> auto-carried to v2
    d2 = tracker.record_widening(
        fingerprint_base="svc|h2|t2",
        template_key="t2",
        old_tokens=["cache", "hit", "region", "us-east"],
        new_tokens=["cache", "hit", "region", "<*>"],
        window_id="w1",
        absorbed_flows=[],
    )
    assert d2.active_version == 2 and d2.pending_version is None

    templates = [
        {"key": "t1", "version": 2, "tokens": ["<*>", "login", "succeeded"], "size": 5},
        {"key": "t2", "version": 2, "tokens": ["cache", "hit", "region", "<*>"], "size": 5},
    ]
    tree = {
        "3": {"ids": [], "children": {"auth": ["t1"]}},
        "4": {"ids": [], "children": {"cache": ["t2"]}},
    }

    ev1 = {"service": {"name": "svc"}, "body": {"text": "auth login succeeded"}}
    fp1 = fingerprint.compute_fingerprint(ev1)
    k1_v1 = fingerprint.format_fingerprint_key(fp1.source_identity, fp1.fieldset_hash, "t1", 1)
    k1_v2 = fingerprint.format_fingerprint_key(fp1.source_identity, fp1.fieldset_hash, "t1", 2)

    ev2 = {"service": {"name": "svc"}, "body": {"text": "cache hit region eu-west"}}
    fp2 = fingerprint.compute_fingerprint(ev2)
    k2_v1 = fingerprint.format_fingerprint_key(fp2.source_identity, fp2.fieldset_hash, "t2", 1)

    # Binding to pinned v1 + auto-carried v1 (rewritten to v2) succeeds
    ri = bundle_compiler.ReleaseInput(
        flows=_sample_flows(),
        bindings=[
            bundle_compiler.BindingSpec(fingerprint_key=k1_v1, flow="ops_default"),
            bundle_compiler.BindingSpec(fingerprint_key=k2_v1, flow="crit_ops"),
        ],
        sink_registry=standard_registry,
        templates=templates,
        tree=tree,
        widening_tracker=tracker,
        min_support=2,
    )
    files = bundle_compiler.compile_release(ri)
    compiled_tpls = {t["key"]: t for t in json.loads(files["templates.json"].decode("utf-8"))}
    assert compiled_tpls["t1"]["version"] == 1
    assert compiled_tpls["t1"]["tokens"] == ["auth", "login", "succeeded"]
    assert compiled_tpls["t2"]["version"] == 2
    assert compiled_tpls["t2"]["tokens"] == ["cache", "hit", "region", "<*>"]

    decisions = json.loads(files["decisions.json"].decode("utf-8"))
    assert k1_v1 in decisions["bindings"]
    k2_v2 = fingerprint.format_fingerprint_key(fp2.source_identity, fp2.fieldset_hash, "t2", 2)
    assert k2_v2 in decisions["bindings"]
    assert k2_v1 not in decisions["bindings"]

    assert bundle_compiler.evaluate(files, ev1)["flow"] == "ops_default"
    assert bundle_compiler.evaluate(files, ev2)["flow"] == "crit_ops"

    # Binding directly to unapproved pending t1@v2 must raise an error naming t1@v2
    ri_bad = bundle_compiler.ReleaseInput(
        flows=_sample_flows(),
        bindings=[bundle_compiler.BindingSpec(fingerprint_key=k1_v2, flow="ops_default")],
        sink_registry=standard_registry,
        templates=templates,
        tree=tree,
        widening_tracker=tracker,
        min_support=2,
    )
    with pytest.raises(ValueError, match=r"t1@v2"):
        bundle_compiler.compile_release(ri_bad)


def test_compile_release_scrubs_pii_rebuckets_and_rejects_withheld_or_unknown_bindings(standard_registry):
    from PipelineManager.decision_layer import bundle_compiler

    templates = [
        {"key": "t1", "version": 1, "tokens": ["alice@example.com", "logged", "in"], "size": 10},
        {"key": "t2", "version": 1, "tokens": ["rare", "singleton", "event"], "size": 1},
    ]
    tree = {
        "3": {"ids": [], "children": {"alice@example.com": ["t1"], "rare": ["t2"]}},
    }

    ev1 = {"service": {"name": "auth"}, "body": {"text": "bob@company.org logged in"}}
    fp1 = fingerprint.compute_fingerprint(ev1)
    k1 = fingerprint.format_fingerprint_key(fp1.source_identity, fp1.fieldset_hash, "t1", 1)

    # Withheld template t2 must NOT be silently dropped if bound
    ev2 = {"service": {"name": "auth"}, "body": {"text": "rare singleton event"}}
    fp2 = fingerprint.compute_fingerprint(ev2)
    k2 = fingerprint.format_fingerprint_key(fp2.source_identity, fp2.fieldset_hash, "t2", 1)

    ri_withheld = bundle_compiler.ReleaseInput(
        flows=_sample_flows(),
        bindings=[bundle_compiler.BindingSpec(fingerprint_key=k2, flow="ops_default")],
        sink_registry=standard_registry,
        templates=templates,
        tree=tree,
        min_support=2,
    )
    with pytest.raises(ValueError, match=r"withheld.*t2|t2.*withheld"):
        bundle_compiler.compile_release(ri_withheld)

    # Unknown template t999 must raise an error naming t999
    k_unknown = fingerprint.format_fingerprint_key(fp1.source_identity, fp1.fieldset_hash, "t999", 1)
    ri_unknown = bundle_compiler.ReleaseInput(
        flows=_sample_flows(),
        bindings=[bundle_compiler.BindingSpec(fingerprint_key=k_unknown, flow="ops_default")],
        sink_registry=standard_registry,
        templates=templates,
        tree=tree,
        min_support=2,
    )
    with pytest.raises(ValueError, match=r"t999"):
        bundle_compiler.compile_release(ri_unknown)

    # Valid compile scrubs alice@example.com -> <*>, re-buckets under <*>, withholds t2
    ri_ok = bundle_compiler.ReleaseInput(
        flows=_sample_flows(),
        bindings=[bundle_compiler.BindingSpec(fingerprint_key=k1, flow="ops_default")],
        sink_registry=standard_registry,
        templates=templates,
        tree=tree,
        min_support=2,
    )
    files = bundle_compiler.compile_release(ri_ok)
    compiled_tpls = json.loads(files["templates.json"].decode("utf-8"))
    assert len(compiled_tpls) == 1
    assert compiled_tpls[0]["tokens"][0] == "<*>"
    assert "alice@example.com" not in files["templates.json"].decode("utf-8")
    assert "alice@example.com" not in files["tree.json"].decode("utf-8")

    compiled_tree = json.loads(files["tree.json"].decode("utf-8"))
    assert "t1" in compiled_tree["3"]["children"]["<*>"]
    assert bundle_compiler.evaluate(files, ev1)["flow"] == "ops_default"


def test_evaluate_conditions_fallthrough_no_winner_to_holding_and_immutability(standard_registry):
    from PipelineManager.decision_layer import bundle_compiler

    templates = [{"key": "t1", "version": 1, "tokens": ["checkout", "attempt", "<NUM>"], "size": 5}]
    tree = {"3": {"ids": [], "children": {"checkout": ["t1"]}}}

    base_ev = {
        "service": {"name": "checkout"},
        "body": {"text": "checkout attempt 77"},
        "attributes": {"amount": 250, "tier": "vip"},
    }
    fp = fingerprint.compute_fingerprint(base_ev)
    fp_key = fingerprint.format_fingerprint_key(fp.source_identity, fp.fieldset_hash, "t1", 1)

    flows = [
        contracts.FlowDefinition(flow="vip_high", precedence=10, out={"es_main": "logs-vip"}),
        contracts.FlowDefinition(flow="std_mid", precedence=20, out={"es_main": "logs-mid"}),
    ]
    bindings = [
        # Passed out of precedence order intentionally
        bundle_compiler.BindingSpec(
            fingerprint_key=fp_key,
            when={"op": "gte", "field": "attributes.amount", "value": 100},
            flow="std_mid",
        ),
        bundle_compiler.BindingSpec(
            fingerprint_key=fp_key,
            when={
                "op": "all",
                "args": [
                    {"op": "eq", "field": "attributes.tier", "value": "vip"},
                    {"op": "gt", "field": "attributes.amount", "value": 500},
                ],
            },
            flow="vip_high",
        ),
    ]
    files = bundle_compiler.compile_release(
        bundle_compiler.ReleaseInput(
            flows=flows,
            bindings=bindings,
            sink_registry=standard_registry,
            templates=templates,
            tree=tree,
            min_support=2,
        )
    )

    # 1. Higher precedence condition fails (250 <= 500) -> falls through to std_mid (250 >= 100)
    snap = copy.deepcopy(base_ev)
    assert bundle_compiler.evaluate(files, base_ev)["flow"] == "std_mid"
    assert base_ev == snap

    # 2. Both conditions pass -> highest precedence (vip_high) wins
    ev_vip = copy.deepcopy(base_ev)
    ev_vip["attributes"]["amount"] = 999
    assert bundle_compiler.evaluate(files, ev_vip)["flow"] == "vip_high"

    # 3. Missing / mismatched types return false -> no winner -> holding
    ev_mismatch = copy.deepcopy(base_ev)
    ev_mismatch["attributes"]["amount"] = "not-a-number"
    assert bundle_compiler.evaluate(files, ev_mismatch)["flow"] == "holding"

    # 4. Unmatched log line -> holding
    ev_miss = {"service": {"name": "checkout"}, "body": {"text": "completely unseen message"}, "attributes": {"amount": 999, "tier": "vip"}}
    assert bundle_compiler.evaluate(files, ev_miss)["flow"] == "holding"

    # 5. Mutating files dict invalidates evaluate() cache cleanly
    mutated = dict(files)
    dec = json.loads(mutated["decisions.json"].decode("utf-8"))
    dec["bindings"] = {}
    mutated["decisions.json"] = json.dumps(dec).encode("utf-8")
    assert bundle_compiler.evaluate(mutated, ev_vip)["flow"] == "holding"


def test_compile_release_explicit_rewrites_structural_events_and_unknown_flow(standard_registry):
    from PipelineManager.decision_layer import bundle_compiler

    templates = [{"key": "t2", "version": 1, "tokens": ["job", "done", "<NUM>"], "size": 5}]
    tree = {"3": {"ids": [], "children": {"job": ["t2"]}}}

    struct_ev = {
        "service": {"name": "worker"},
        "event": {"name": "job.complete"},
        "body": {"text": ""},
        "attributes": {"duration_ms": 12},
    }
    struct_fp = fingerprint.compute_fingerprint(struct_ev)
    assert struct_fp.body_kind == "empty"
    assert struct_fp.template_key.startswith("s")

    text_ev = {"service": {"name": "worker"}, "body": {"text": "job done 7"}}
    text_fp = fingerprint.compute_fingerprint(text_ev)
    old_k = fingerprint.format_fingerprint_key(text_fp.source_identity, text_fp.fieldset_hash, "t1", 1)

    files = bundle_compiler.compile_release(
        bundle_compiler.ReleaseInput(
            flows=_sample_flows(),
            bindings=[
                bundle_compiler.BindingSpec(fingerprint_key=old_k, flow="crit_ops"),
                bundle_compiler.BindingSpec(fingerprint_key=struct_fp.fingerprint_key, flow="ops_default"),
            ],
            sink_registry=standard_registry,
            templates=templates,
            tree=tree,
            template_rewrites={"t1@v1": "t2@v1"},
            structural_keys=[struct_fp.template_key],
            min_support=2,
        )
    )
    assert bundle_compiler.evaluate(files, text_ev)["flow"] == "crit_ops"
    assert bundle_compiler.evaluate(files, struct_ev)["flow"] == "ops_default"

    # Unknown flow name in binding raises ValueError naming it
    with pytest.raises(ValueError, match="nonexistent_flow"):
        bundle_compiler.compile_release(
            bundle_compiler.ReleaseInput(
                flows=_sample_flows(),
                bindings=[bundle_compiler.BindingSpec(fingerprint_key=struct_fp.fingerprint_key, flow="nonexistent_flow")],
                sink_registry=standard_registry,
                templates=templates,
                tree=tree,
                min_support=2,
            )
        )


def test_compile_release_with_spike_002_templates_and_spike_004_flows_matches_204k_reference():
    from PipelineManager.decision_layer import bundle_compiler

    corpus_dir = _require_corpus_dir()
    s4_release = _load_spike_004_release_module()

    templates = json.loads((corpus_dir / "templates.json").read_text(encoding="utf-8"))
    tree = json.loads((corpus_dir / "tree.json").read_text(encoding="utf-8"))
    masks = json.loads((corpus_dir / "masks.json").read_text(encoding="utf-8"))
    reference = json.loads((corpus_dir / "reference.json").read_text(encoding="utf-8"))

    registry = contracts.SinkRegistry(
        [
            contracts.SinkDefinition(id="es_main", kind="elasticsearch"),
            contracts.SinkDefinition(id="s3_archive", kind="s3", provider="s3", vault=False),
        ]
    )

    # Map Spike 004 FLOWS into contract-compliant FlowDefinitions
    flow_defs = [
        contracts.FlowDefinition(flow="ops", precedence=10, out={"es_main": "logs-ops"}),
        contracts.FlowDefinition(flow="access", precedence=20, out={"es_main": "logs-access", "s3_archive": "access"}),
        contracts.FlowDefinition(flow="cold", precedence=30, out={"s3_archive": "cold"}),
        contracts.FlowDefinition(
            flow="restricted",
            precedence=40,
            out={"es_main": "logs-restricted"},
            redact=["attributes.user.email"],
        ),
        contracts.FlowDefinition(
            flow="debug",
            precedence=50,
            out={"es_main": "logs-debug"},
            sample_permille=100,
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

    seq = 3
    # Build synthetic representative event shape matching ref.ndjson lines
    # Check first line to verify event fields
    ref_path = corpus_dir / "ref.ndjson"
    with ref_path.open("rt", encoding="utf-8") as fh:
        sample_ev = json.loads(fh.readline())
    # Ensure we discover all (source_identity, fieldset_hash) combinations present in ref.ndjson or uniform shape
    fp_pairs: set[tuple[str, str]] = set()
    ref_events: list[dict] = []
    with ref_path.open("rt", encoding="utf-8") as fh:
        for line in fh:
            ev = json.loads(line)
            ref_events.append(ev)
            fp = fingerprint.compute_fingerprint(ev)
            fp_pairs.add((fp.source_identity, fp.fieldset_hash))

    assert len(ref_events) == len(reference) == 204_000

    bindings = []
    for src_id, fhash in sorted(fp_pairs):
        for t in templates:
            cid = int(t["id"])
            if (cid + seq) % 13 == 0:
                continue  # revoked -> holding
            flow_name = s4_release.FLOWS[(cid + seq) % 7]["flow"]
            fp_key = fingerprint.format_fingerprint_key(src_id, fhash, f"t{cid}", 1)
            bindings.append(bundle_compiler.BindingSpec(fingerprint_key=fp_key, flow=flow_name))

    ri = bundle_compiler.ReleaseInput(
        flows=flow_defs,
        bindings=bindings,
        sink_registry=registry,
        templates=templates,
        tree=tree,
        masks=masks,
        min_support=1,
    )
    files = bundle_compiler.compile_release(ri)
    compiled = bundle_compiler.CompiledRelease.from_files(files)

    mismatches = 0
    first_mismatch = None
    for idx, (ev, exp_id) in enumerate(zip(ref_events, reference)):
        actual_row = compiled.evaluate(ev)
        _, exp_row = s4_release.expected(exp_id, seq, renumber=False)
        if actual_row["flow"] != exp_row["flow"]:
            mismatches += 1
            if first_mismatch is None:
                first_mismatch = (idx, exp_id, exp_row["flow"], actual_row["flow"])

    assert mismatches == 0, f"{mismatches} routing mismatches vs release.expected() (first: {first_mismatch})"
