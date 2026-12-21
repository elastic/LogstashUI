#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Integration parity proof between pure-Python drain_engine and drain3==0.9.11 oracle."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from PipelineManager.decision_layer import drain_engine

pytestmark = pytest.mark.integration

_CORPUS_SUBDIR = "spike-002-release"
_MIN_BENCH_LINES = 200_000
_MIN_REF_LINES = 204_000


def _require_corpus_dir() -> Path:
    base = Path(
        os.environ.get(
            "DECISION_LAYER_CORPUS",
            os.path.expanduser("~/.local/share/logstashui-decision-layer"),
        )
    )
    corpus_dir = base / _CORPUS_SUBDIR
    assert corpus_dir.is_dir(), (
        f"Missing parity corpus directory: {corpus_dir} "
        "(set DECISION_LAYER_CORPUS or provision spike-002-release)"
    )
    sha_file = corpus_dir / "SHA256SUMS"
    assert sha_file.is_file(), f"Missing SHA256SUMS in {corpus_dir}"
    for raw_line in sha_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        expected_hash, rel_name = line.split(None, 1)
        target = corpus_dir / rel_name.strip()
        assert target.is_file(), f"Missing corpus file listed in SHA256SUMS: {rel_name}"
        h = hashlib.sha256()
        with target.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        assert h.hexdigest() == expected_hash, f"SHA256 mismatch for {rel_name}"
    return corpus_dir


def _new_drain3_oracle():
    from drain3 import TemplateMiner
    from drain3.template_miner_config import TemplateMinerConfig

    cfg = TemplateMinerConfig()
    cfg.drain_sim_th = 0.5
    cfg.drain_depth = 4
    cfg.drain_max_children = 100
    cfg.profiling_enabled = False
    return TemplateMiner(persistence_handler=None, config=cfg)


def _export_drain3_tree(miner) -> dict[str, dict]:
    tree: dict[str, dict] = {}
    for count_str, node in miner.drain.root_node.key_to_child_node.items():
        tree[count_str] = {
            "ids": list(node.cluster_ids),
            "children": {tok: list(ch.cluster_ids) for tok, ch in node.key_to_child_node.items()},
        }
    return tree


def _export_drain3_templates(miner) -> list[dict]:
    return [
        {"id": c.cluster_id, "tokens": list(c.log_template_tokens), "size": c.size}
        for c in miner.drain.clusters
    ]


def test_drain_mining_parity_with_drain3_on_200k_corpus_and_edge_cases():
    corpus_dir = _require_corpus_dir()
    bench_path = corpus_dir / "bench.ndjson"

    oracle = _new_drain3_oracle()
    pure = drain_engine.DrainMiner(
        sim_th=0.5,
        depth=4,
        max_children=100,
        masking_enabled=False,
    )

    processed = 0
    with bench_path.open("rt", encoding="utf-8") as fh:
        for line in fh:
            if processed >= _MIN_BENCH_LINES:
                break
            msg = json.loads(line)["message"]
            masked = drain_engine.mask_message(msg, enabled=True)
            res_oracle = oracle.add_log_message(masked)
            res_pure = pure.add_log_message(masked)
            assert res_pure["cluster_id"] == res_oracle["cluster_id"], (
                f"cluster_id divergence at line {processed}"
            )
            assert res_pure["change_type"] == res_oracle["change_type"], (
                f"change_type divergence at line {processed}"
            )
            assert res_pure["cluster_size"] == res_oracle["cluster_size"], (
                f"cluster_size divergence at line {processed}"
            )
            processed += 1

    assert processed == _MIN_BENCH_LINES
    assert pure.export_templates() == _export_drain3_templates(oracle)
    assert pure.export_tree() == _export_drain3_tree(oracle)

    # Edge-case synthetic stream: length-0, length-1, token-0 wildcards, wildcard-heavy ties, non-ASCII WS
    edge_lines = [
        "",
        "   \u00a0\u3000\t ",
        "heartbeat",
        "42",
        "10.1.2.3",
        "alpha job finished ok",
        "beta job finished ok",
        "gamma\u2003job\u00a0finished\u3000café123",
        "tie head one two",
        "tie head alpha beta",
        "tie middle one two",
        "tie middle gamma two",
        "tie wildcard one two",
        "tie other one two",
        "tie second one two",
        "service café456 started",
        "service café789 started",
    ]
    edge_oracle = _new_drain3_oracle()
    edge_pure = drain_engine.DrainMiner(sim_th=0.5, depth=4, max_children=100, masking_enabled=False)

    for idx, raw in enumerate(edge_lines):
        masked = drain_engine.mask_message(raw, enabled=True)
        ro = edge_oracle.add_log_message(masked)
        rp = edge_pure.add_log_message(masked)
        assert rp["cluster_id"] == ro["cluster_id"], f"edge cluster_id mismatch at {idx}"
        assert rp["change_type"] == ro["change_type"], f"edge change_type mismatch at {idx}"

    assert edge_pure.export_templates() == _export_drain3_templates(edge_oracle)
    assert edge_pure.export_tree() == _export_drain3_tree(edge_oracle)

    # Verify match() agreement across edge stream including tie-break queries
    edge_matcher = drain_engine.TreeMatcher(edge_pure.export_templates(), edge_pure.export_tree())
    for idx, raw in enumerate(edge_lines + ["tie head one two", "omega job finished ok", "missing line x"]):
        masked = drain_engine.mask_message(raw, enabled=True)
        mo = edge_oracle.match(masked)
        mp = edge_pure.match(masked)
        mt = edge_matcher.match(masked)
        oid = mo.cluster_id if mo is not None else None
        pid = mp.cluster_id if mp is not None else None
        assert pid == oid, f"DrainMiner.match divergence on edge probe {idx}: {pid} != {oid}"
        assert mt == oid, f"TreeMatcher.match divergence on edge probe {idx}: {mt} != {oid}"


def test_drain_matching_parity_against_204k_reference_corpus():
    corpus_dir = _require_corpus_dir()

    masks = json.loads((corpus_dir / "masks.json").read_text(encoding="utf-8"))
    assert masks["whitespace"] == drain_engine.WHITESPACE_CLASS
    assert [tuple(r) for r in masks["rules"]] == list(drain_engine.DEFAULT_MASKING_RULES)

    templates = json.loads((corpus_dir / "templates.json").read_text(encoding="utf-8"))
    tree = json.loads((corpus_dir / "tree.json").read_text(encoding="utf-8"))
    reference = json.loads((corpus_dir / "reference.json").read_text(encoding="utf-8"))
    assert len(reference) >= _MIN_REF_LINES

    matcher = drain_engine.TreeMatcher(templates, tree)

    checked = 0
    mismatches = 0
    first_mismatch: tuple[int, int | None, int | str | None] | None = None
    with (corpus_dir / "ref.ndjson").open("rt", encoding="utf-8") as fh:
        for idx, (line, expected_id) in enumerate(zip(fh, reference)):
            msg = json.loads(line)["message"]
            masked = drain_engine.mask_message(msg, enabled=True)
            actual_id = matcher.match(masked)
            if actual_id != expected_id:
                mismatches += 1
                if first_mismatch is None:
                    first_mismatch = (idx, expected_id, actual_id)
            checked += 1

    assert checked == len(reference)
    assert checked >= _MIN_REF_LINES
    assert mismatches == 0, (
        f"{mismatches} matching differences vs drain3 reference.json "
        f"(first at index {first_mismatch})"
    )

    # Also prove tie-break sensitivity against drain3 oracle when multiple clusters match at sim=1.0
    tie_oracle = _new_drain3_oracle()
    for line in [
        "cmd alpha one",
        "cmd alpha two",   # cluster 1 -> ["cmd", "alpha", "<*>"] (1 wildcard)
        "cmd beta three",
        "cmd gamma three",
        "cmd delta four",  # widens cluster 2 -> ["cmd", "<*>", "<*>"] (2 wildcards)
    ]:
        tie_oracle.add_log_message(line)
    tie_matcher = drain_engine.TreeMatcher(
        _export_drain3_templates(tie_oracle),
        _export_drain3_tree(tie_oracle),
    )
    # "cmd alpha three" matches cluster 1 (1 wildcard) AND cluster 2 (2 wildcards); drain3 picks 2 (higher param_count)
    oracle_match = tie_oracle.match("cmd alpha three")
    assert oracle_match is not None
    assert tie_matcher.match("cmd alpha three") == oracle_match.cluster_id
