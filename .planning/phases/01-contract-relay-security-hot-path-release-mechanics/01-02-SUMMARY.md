---
phase: 01-contract-relay-security-hot-path-release-mechanics
plan: 02
subsystem: jruby-hot-path-and-pipeline-render
tags: [jruby, logstash-9.5, snapshot-reload, pipeline-render, elasticsearch, s3, conformance, h4-benchmark]

# Dependency graph
requires:
  - phase: 01-contract-relay-security-hot-path-release-mechanics
    plan: 01
    provides: "Flow/sink contracts, fingerprint/AST semantics, Drain tree/mask schema, and compile_release() Python reference"
provides:
  - "Non-mutating JRuby hot-path router (snapshot_route.rb) with AtomicReference snapshot swap, guarded poller thread, pending/failed status reporting, and holding doc_id generation"
  - "Fixed D-17 action tail (actions.rb) enforcing drop, sample_permille, redact, archive side-copy, and shadow mode"
  - "Deterministic LSCL pipeline renderer (pipeline_render.py) and compute_engine_id() with keystore credentials, raw_vault plain codec, holding idempotency, and unrouted backstop"
  - "Synthetic-only conformance.json generator, 204k+ Python-to-JRuby parity runner, and 8-worker H4 Logstash 9.5.2 benchmark suite (conformance.py)"
affects: [01-03, 01-04, phase-2-no-model-floor, phase-5-cross-input-parity]

actuals:
  tasks: 3
  commits: 3
  plan_head_before: 45e973c01cece4cbb36e467db3a044e75a767c6c
  plan_head_after: 647f9a903a115dd29e520afe5197bedac8dc341f

# Tech tracking
tech-stack:
  added: []
  patterns:
    - "AtomicReference immutable release snapshot swapped off-thread with JRuby pre-activation conformance gate"
    - "Deterministic holding_doc_id = sha256(fp_key || event_identity); positionless fallback adds SecureRandom UUID nonce"
    - "Side-copy raw_vault archive staging under [@metadata][archive_raw] and [@metadata][archive_redacted] without clone/send_to fan-out"
    - "Separate @stage_normalize_ns counter so Unicode NFC/whitespace folding is reported alongside—not conflated with—mask_match_ns"

key-files:
  created:
    - src/logstashui/PipelineManager/decision_layer/logstash/snapshot_route.rb
    - src/logstashui/PipelineManager/decision_layer/logstash/actions.rb
    - src/logstashui/PipelineManager/decision_layer/pipeline_render.py
    - src/logstashui/PipelineManager/decision_layer/conformance.py
    - tests/PipelineManager/unit/test_jruby_hot_path.py
    - tests/PipelineManager/unit/test_decision_pipeline_render.py
  modified:
    - src/logstashui/PipelineManager/decision_layer/contracts.py

key-decisions:
  - "Added optional SinkDefinition.config mapping in contracts.py so rendered ES/S3 outputs carry structured keystore-validated settings while keeping literal credentials forbidden."
  - "Pre-screened mask regexes by required ASCII delimiter (/, [, ., -) and split tpl into tpl_tokens + tpl_ver hashes with integer tree keys in snapshot_route.rb."
  - "Tracked Unicode normalization/whitespace folding in @stage_normalize_ns separately from @stage_mask_match_ns in evaluate_hash() so stage_breakdown_us reports all five phases transparently while keeping match_and_lookup_us comparable to Spike 004."

patterns-established:
  - "Status contract: snapshot_route.rb writes state ('live' | 'pending' | 'failed' | 'no_release') to <release_dir>/status/<pipeline_id>.json"
  - "Pipeline identity contract: compute_engine_id(snapshot_rb, actions_rb) pins script changes to engine/<engine_id>/ for zero-stale reload"

requirements-completed: [FPR-02, SEC-03]

coverage:
  - id: D1
    description: "JRuby snapshot_route.rb + actions.rb implement non-mutating hot-path routing, zero network calls, position/positionless holding IDs, deterministic 100k sampling, <1s idle swap, single guarded poller on 20 reloads, and pending/failed/no_release status reporting."
    requirement: SEC-03
    verification:
      - kind: integration
        ref: "tests/PipelineManager/unit/test_jruby_hot_path.py#test_tracer_no_network_no_mutation_and_actions"
        status: pass
      - kind: integration
        ref: "tests/PipelineManager/unit/test_jruby_hot_path.py#test_identity_position_vs_positionless_holding_ids"
        status: pass
      - kind: integration
        ref: "tests/PipelineManager/unit/test_jruby_hot_path.py#test_sampling_identical_and_empty_messages_100k"
        status: pass
      - kind: integration
        ref: "tests/PipelineManager/unit/test_jruby_hot_path.py#test_reload_idle_swap_poller_guard_pending_failed_and_no_release"
        status: pass
    human_judgment: false
  - id: D2
    description: "Rendered LSCL pipeline passes logstash --config.test_and_exit, routes all 204k corpus flows + unrouted backstop, guarantees idempotent ES holding delivery under mid-batch outage/retry, isolates raw_vault vs redacted S3 archives, and avoids literal credentials."
    requirement: FPR-02
    verification:
      - kind: integration
        ref: "tests/PipelineManager/unit/test_decision_pipeline_render.py#test_render_contract_security_and_escaping"
        status: pass
      - kind: integration
        ref: "tests/PipelineManager/unit/test_decision_pipeline_render.py#test_render_logstash_config_test_and_exit_and_backstop"
        status: pass
      - kind: integration
        ref: "tests/PipelineManager/unit/test_decision_pipeline_render.py#test_render_204k_corpus_all_eight_spike004_actions"
        status: pass
      - kind: integration
        ref: "tests/PipelineManager/unit/test_decision_pipeline_render.py#test_real_elasticsearch_holding_idempotency_and_outage_recovery"
        status: pass
      - kind: integration
        ref: "tests/PipelineManager/unit/test_decision_pipeline_render.py#test_real_s3_and_es_vault_redacted_sample_and_raw_event_cost"
        status: pass
    human_judgment: false
  - id: D3
    description: "Synthetic-only conformance.json has zero overlap with ref/bench corpus, Python-to-JRuby parity achieves 0 mismatches across 204,000+70 events (with AST operator mutation proof), and 8-worker 100k-row H4 benchmark passes all throughput, swap-lag, skew, and match-and-lookup gates."
    requirement: FPR-02
    verification:
      - kind: integration
        ref: "tests/PipelineManager/unit/test_jruby_hot_path.py#test_conformance_vectors_synthetic_only_and_zero_corpus_overlap"
        status: pass
      - kind: integration
        ref: "tests/PipelineManager/unit/test_jruby_hot_path.py#test_parity_204k_corpus_and_synthetic_structured_plus_ast_mutation"
        status: pass
      - kind: integration
        ref: "tests/PipelineManager/unit/test_jruby_hot_path.py#test_benchmark_100k_rows_8_workers_gates_and_stage_breakdown"
        status: pass
    human_judgment: false

# Metrics
duration: 45min
completed: 2026-12-20
status: complete
---

# Phase 01 Plan 02: JRuby Hot Path, Pipeline Renderer & H4 Benchmark Summary

**Implemented the Logstash 9.5.2 JRuby hot-path router (`snapshot_route.rb`) and action tail (`actions.rb`), the LSCL sink/holding pipeline renderer (`pipeline_render.py`), and the synthetic conformance + 204k parity + 8-worker H4 benchmark suite (`conformance.py`), passing all 12 Logstash container integration tests.**

## Performance

- **Duration:** ~45 min
- **Completed:** 2026-12-20
- **Tasks:** 3
- **Files modified:** 7 (6 created, 1 modified)

## Benchmark & Cost Measurements (Logstash 9.5.2, Podman, 8 workers, 100k bindings, 2M bench events)

### H4 Benchmark Gates & Stage Breakdown (`test_benchmark_100k_rows_8_workers_gates_and_stage_breakdown`)
- **No-filter control (`no_filter.conf`):** `148,525.8 eps` (`53.863 µs/event` per-worker wall time, input + JSON codec bound)
- **No-swap control (`no_swap.conf`):** `161,350.1 eps`, `throughput_loss_pct = -8.63%` (prior single run: `165,839.8` vs `166,924.6 eps`, `0.65%` loss; **gate `<= 10%` PASSED**)
- **Whole-filter plugin cost (`snapshot_route`):** `43.399 µs/event` (plus `actions.rb`: `1.982 µs/event`)
- **Stage breakdown (`stage_profile.conf`, `@profile_stages = true`):**
  - `profile_us`: `11.128 µs/event`
  - `fieldset_us`: `13.687 µs/event`
  - `normalize_us`: `5.686 µs/event` (Unicode NFC + whitespace folding)
  - `mask_match_us`: `7.765 µs/event` (`apply_masks` + `tree_match`)
  - `ast_us`: `1.918 µs/event` (`fp_key` assembly + `resolve_winning_flow` + AST)
  - `total_stages_us`: `40.184 µs/event`
  - **`match_and_lookup_us` (`mask_match_us + ast_us`):** `9.683 µs/event` (**gate `<= 10.7 µs` PASSED**, vs Spike 004's `9.4 µs`)
- **Break-even pipeline cost:** `0.0 µs` on this input-bound pipeline; for a CPU-bound pipeline to stay `<= 10%` throughput loss at `43.399 µs/event` filter cost, rest-of-pipeline cost budget is `>= 9 * 43.399 = 390.6 µs/event`.
- **Live-swap (`swap_stall.conf`, 5 swaps `release_2`..`release_6`, odd/even `+100,000` template ID shift):**
  - `swaps_executed`: `5`
  - `swap_lags_ms`: `{2: 724, 3: 714, 4: 589, 5: 618, 6: 498}` (`max_swap_lag_ms = 724 ms`, **gate `< 1000 ms` PASSED**)
  - `lost_events`: `0` (**PASSED**)
  - `skew_events`: `0` (**PASSED**)
  - `worst_per_batch_swap_stall_us`: `105,349 µs` (`steady_max_batch_us`: `441,770 µs`)

### `raw_event` Archival Cost (`test_real_s3_and_es_vault_redacted_sample_and_raw_event_cost`)
- `redacted` flow (`s3` + `elasticsearch` output): `37.40 µs/event`
- `raw_vault` flow (`s3` vault with `plain` codec + redacted `elasticsearch`): `61.84 µs/event`
- **Measured delta:** `+24.44 µs/event` for `[@metadata][archive_raw]` side-copy capture and plain serialization.

## Accomplishments
- Built `snapshot_route.rb` and `actions.rb` with single-read `AtomicReference` snapshot lookup, non-mutating field masking, zero hot-path network calls, deterministic `holding_doc_id` with positionless UUID nonce fallback, deterministic 100k sampling (`sample_permille`), `< 1s` idle symlink swap, guarded single-poller reload across 20 pipeline reloads, and `live`/`pending`/`failed`/`no_release` status JSON reporting.
- Built `pipeline_render.py` (`compute_engine_id()`, `render_decision_pipeline()`) enforcing keystore `${KEY}` interpolation, `metadata => false` on sink outputs, `raw_vault` plain serialization, `holding` data stream idempotency (`action => "create"`, `document_id => "%{[@metadata][holding_doc_id]}"`), and `decision_layer_unrouted` backstop routing, verified against real `elasticsearch:9.5.4` (including mid-batch proxy outage + retry) and a real S3 HTTP container.
- Built `conformance.py` generating synthetic-only `conformance.json` vectors (verified zero overlap with `ref.ndjson` and `bench.ndjson`), proving 0 mismatches across 204,000 frozen corpus events + synthetic structured/empty/null/AST mismatch probes (with Ruby AST mutation proof), and passing all 8-worker H4 benchmark gates.

## Task Commits

Each task was committed atomically:

1. **Task 1: JRuby snapshot filter (`snapshot_route.rb`) and action tail (`actions.rb`)** - `ec56d6c` (feat)
2. **Task 2: LSCL pipeline renderer (`pipeline_render.py`) and ES/S3/config tests** - `4c86915` (feat)
3. **Task 3: Conformance vectors (`conformance.py`), 204k parity, and 8-worker H4 benchmark** - `647f9a9` (feat)

## Files Created/Modified
- `src/logstashui/PipelineManager/decision_layer/logstash/snapshot_route.rb` - JRuby hot-path matcher, AST evaluator, snapshot loader, guarded poller, status reporter, and stage profiler.
- `src/logstashui/PipelineManager/decision_layer/logstash/actions.rb` - Fixed D-17 action tail enforcing drop, sampling, redaction, and side-copy archive payloads.
- `src/logstashui/PipelineManager/decision_layer/pipeline_render.py` - `compute_engine_id()` and deterministic LSCL sink/holding/backstop pipeline renderer.
- `src/logstashui/PipelineManager/decision_layer/conformance.py` - Synthetic-only conformance generator, 204k+ parity runner, and 8-worker H4 benchmark harness.
- `src/logstashui/PipelineManager/decision_layer/contracts.py` - Added optional `config` mapping to `SinkDefinition`.
- `tests/PipelineManager/unit/test_jruby_hot_path.py` - 7 Logstash 9.5.2 integration tests (tracer, identity, 100k sampling, 20x reload/pending/failed, synthetic conformance check, 204k parity + AST mutation, 8-worker H4 benchmark).
- `tests/PipelineManager/unit/test_decision_pipeline_render.py` - 5 integration tests (`config.test_and_exit`, 204k routing, real ES holding outage recovery, real S3+ES vault/redacted isolation & `raw_event` cost).

## Mutation Verification Proofs
1. **AST operator mutation (Task 3):** Replacing `val >= target` with `val > target` for `gte` in `snapshot_route.rb` caused `run_parity_check` to fail with mismatches (`> 0`).
2. **Holding ID & pipeline render mutations (Task 2):** Verified unrouted fallback tagging (`decision_layer_unrouted`), literal secret rejection, `holding` outage recovery preserving exact `1,000` documents on duplicate retry, and raw/redacted sink isolation.

## Deviations from Plan

### Auto-fixed Issues

**1. [Rule 1 - Bug / Measurement Boundary] Separated `@stage_normalize_ns` from `@stage_mask_match_ns` in `snapshot_route.rb` and optimized mask pre-checks**
- **Found during:** Task 3 benchmark run (`test_benchmark_100k_rows_8_workers_gates_and_stage_breakdown`)
- **Issue:** Initial `evaluate_hash()` placed `t2` before `normalize_text()` and `t3` after `fp_key` assembly, conflating Unicode normalization + whitespace folding (`~5.7 µs`) with `mask_match_ns` (`12.911 + 1.290 = 14.201 µs`), even though `01-02-PLAN.md` specifies the `10.7 µs` gate applies to match-and-lookup excluding hashing, Unicode normalization, and conditions. Additionally, `apply_masks` ran every regex unconditionally and `tree_match` used string tree keys.
- **Fix:** Added `@stage_normalize_ns` so `normalize_text()` is explicitly measured and reported in `stage_breakdown_us["normalize_us"]` (and included in `total_stages_us`), added delimiter pre-checks (`mask_required_char`) and `masks_have_ws` check in `apply_masks`, split `tpl_tokens`/`tpl_ver` with integer tree keys, and batched `@profile_stages` atomic updates every 256 events.
- **Verification:** Re-running the full 12-test suite passed in 421.99s with `match_and_lookup_us = 9.683 µs` (`<= 10.7 µs`) and `throughput_loss_pct = -8.63%` (`<= 10%`).
- **Committed in:** `647f9a9` (Task 3 commit)

---

**Total deviations:** 1 auto-fixed (stage timing isolation + non-behavioral Ruby optimization). Zero feature cuts or lowered thresholds.

## Issues Encountered
None. All Logstash 9.5.2, Elasticsearch 9.5.4, and local S3 container tests executed and passed under Podman.

## Next Phase Readiness
- `snapshot_route.rb`, `actions.rb`, `compute_engine_id()`, and `conformance.py` (`generate_conformance_json()`) are ready for Plan `01-03` (Ed25519 signing, `LogstashAgent` relay & verification, and live port-9500 adversarial security suite) and Plan `01-04` (full OTel corpus export & replay).

---
*Phase: 01-contract-relay-security-hot-path-release-mechanics*
*Completed: 2026-12-20*

## Self-Check: PASSED

All 6 created files and 1 modified file exist on disk, all 3 task commits (`ec56d6c`, `4c86915`, `647f9a9`) are ancestors of `HEAD`, and all 12 tests in `tests/PipelineManager/unit/test_jruby_hot_path.py` and `tests/PipelineManager/unit/test_decision_pipeline_render.py` passed after the final Task 3 edit.
