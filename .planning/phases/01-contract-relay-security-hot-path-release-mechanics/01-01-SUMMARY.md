---
phase: 01-contract-relay-security-hot-path-release-mechanics
plan: 01
subsystem: decision-layer-core
tags: [contracts, fingerprinting, ast, drain3-parity, widening, scrubber, bundle-compiler]

# Dependency graph
requires: []
provides:
  - "Declarative flow contracts, SinkRegistry, R-08 object_storage union, and D-02 raw_vault boundary (contracts.py)"
  - "Universal read-only fingerprinter across otel_native/ecs_beats/syslog profiles with structural synthesis (fingerprint.py)"
  - "Linear-time regex-free AST evaluator with D-14 fail-closed false on missing/mismatched types (ast_eval.py)"
  - "Pure-Python stdlib-JSON DrainMiner & TreeMatcher proven equal to drain3==0.9.11 (drain_engine.py)"
  - "R10 template-widening lifecycle with intra-window deduplication and v1 pinning (widening.py)"
  - "PRIV-01 literal PII/PAN/secret <*> scrubber with token-0 tree re-bucketing and singleton hold (scrubber.py)"
  - "Deterministic compile_release() and CompiledRelease.evaluate() matching 204k reference routing (bundle_compiler.py)"
affects: [01-02, 01-03, 01-04, phase-2-no-model-floor, phase-3-egress-privacy]

actuals:
  tokens: 42887
  tasks: 5
  commits: 5
  plan_head_before: b8ce9e7b5d1556ba06747cf450c977227804d0c0
  plan_head_after: c7b4a064e439240bace5cc52de869b63634b1943

# Tech tracking
tech-stack:
  added: []
  patterns:
    - "Pure-Python stdlib-JSON Drain tree compilation (zero jsonpickle or drain3 runtime imports)"
    - "Immutable event inspection: transient masking and evaluation never mutate caller event dicts"
    - "Single-winner precedence flow rows with side-copy archive semantics (no clone/send_to fan-out)"
    - "Deterministic byte-exact release bundles via sorted JSON keys and canonical binding ordering"

key-files:
  created:
    - src/logstashui/PipelineManager/decision_layer/__init__.py
    - src/logstashui/PipelineManager/decision_layer/contracts.py
    - src/logstashui/PipelineManager/decision_layer/fingerprint.py
    - src/logstashui/PipelineManager/decision_layer/ast_eval.py
    - src/logstashui/PipelineManager/decision_layer/drain_engine.py
    - src/logstashui/PipelineManager/decision_layer/widening.py
    - src/logstashui/PipelineManager/decision_layer/scrubber.py
    - src/logstashui/PipelineManager/decision_layer/bundle_compiler.py
    - tests/PipelineManager/unit/test_decision_layer_core.py
    - tests/PipelineManager/unit/test_decision_bundle_compiler.py
    - tests/PipelineManager/unit/test_decision_layer_drain_parity.py
  modified:
    - .planning/phases/01-contract-relay-security-hot-path-release-mechanics/01-01-APPROVALS.md

key-decisions:
  - "D-02 locked: archive_payload_mode defaults to 'redacted'; 'raw_vault' requires trust_tier='high', non-empty human_approval_id, and one dedicated vault=true sink."
  - "Promoted pure-Python stdlib-JSON DrainMiner/TreeMatcher after proving 0 mining diffs (200k+ lines) and 0 matching diffs (204k reference lines) against drain3==0.9.11."
  - "Calibrated scrubber entropy filter to inspect RHS on key=value secrets and require digit or base64 +/ mixing on 20+ char tokens so CamelCase/hyphenated identifiers do not false-positive."

patterns-established:
  - "Fingerprint key wire format: <percent-escaped source_identity>|<fieldset_hash>|<template_key>@v<n>"
  - "Release artifact contract: decisions.json, templates.json, tree.json, masks.json, schema_profiles.json"

requirements-completed: [FLOW-01, FPR-01, FPR-03, PRIV-01]

coverage:
  - id: D1
    description: "D-02 raw-vault archive boundary approved by MA and enforced in flow/sink contracts alongside R-08 object_storage provider union and single-winner precedence."
    requirement: FLOW-01
    verification:
      - kind: unit
        ref: "tests/PipelineManager/unit/test_decision_layer_core.py#test_contracts_row_contract_accepts_and_rejects_every_rule"
        status: pass
      - kind: other
        ref: "grep -qE '^D-02: approved by MA 20[0-9]{2}-[0-9]{2}-[0-9]{2}' .planning/phases/01-contract-relay-security-hot-path-release-mechanics/01-01-APPROVALS.md"
        status: pass
    human_judgment: false
  - id: D2
    description: "Universal fingerprinter computes instance-free source_identity, canonical sorted fieldset SHA-256 hash, structural synthesis for empty/null/dict bodies, and linear-time regex-free AST evaluation without mutating events."
    requirement: FPR-01
    verification:
      - kind: unit
        ref: "tests/PipelineManager/unit/test_decision_layer_core.py#test_tracer_end_to_end_event_to_flow_row_without_mutation"
        status: pass
      - kind: unit
        ref: "tests/PipelineManager/unit/test_decision_layer_core.py#test_ast_eval_all_operators_and_type_mismatch_false"
        status: pass
    human_judgment: false
  - id: D3
    description: "Pure-Python Drain miner/matcher achieves exact mining and matching parity with drain3==0.9.11 across 200k+ bench lines, edge cases, and 204k reference lines, with R10 widening deduplication and v1 pinning."
    requirement: FPR-03
    verification:
      - kind: integration
        ref: "uv run --with drain3==0.9.11 pytest tests/PipelineManager/unit/test_decision_layer_drain_parity.py --no-cov -x"
        status: pass
      - kind: unit
        ref: "tests/PipelineManager/unit/test_decision_layer_core.py#test_widening_r10_intra_window_dedup_and_pinning_lifecycle"
        status: pass
    human_judgment: false
  - id: D4
    description: "PRIV-01 literal PII/PAN/secret <*> scrubber promotes flagged literals, re-buckets token-0 <*> in tree.json without empty tokens, and withholds unpinned singletons."
    requirement: PRIV-01
    verification:
      - kind: unit
        ref: "tests/PipelineManager/unit/test_decision_layer_core.py#test_scrubber_promotes_pii_rebuckets_token0_and_withholds_unpinned_singletons"
        status: pass
    human_judgment: false
  - id: D5
    description: "Deterministic compile_release() and CompiledRelease.evaluate() satisfy release contract, reject withheld/unknown bindings, and match all 204,000 Spike 002/004 reference routing decisions."
    requirement: FLOW-01
    verification:
      - kind: unit
        ref: "tests/PipelineManager/unit/test_decision_bundle_compiler.py#test_compile_release_with_spike_002_templates_and_spike_004_flows_matches_204k_reference"
        status: pass
    human_judgment: false

# Metrics
duration: 35min
completed: 2026-12-20
status: complete
---

# Phase 01 Plan 01: Core Decision-Layer Contract, Fingerprinter, Drain Parity & Bundle Compiler Summary

**Implemented `PipelineManager.decision_layer` with D-02 raw-vault contracts, instance-free universal fingerprinting, linear regex-free AST evaluation, drain3-equivalent pure-Python Drain routing, R10 widening lifecycle, PRIV-01 `<*>` PII scrubbing, and deterministic `compile_release()` verified across 204,000 reference events.**

## Performance

- **Duration:** ~35 min
- **Started:** 2026-12-20T22:05:00-05:00
- **Completed:** 2026-12-20T22:39:45-05:00
- **Tasks:** 5
- **Files modified:** 12 (11 created, 1 modified)

## Accomplishments
- Locked the one-way `D-02` raw-vault archive boundary in `01-01-APPROVALS.md` and enforced `SinkRegistry`, `R-08` `object_storage` union (`s3` active, `gcs` reserved behind flag, `azure` rejected), and single-winner precedence in `contracts.py`.
- Built the universal fingerprinter (`fingerprint.py`) across `otel_native`, `ecs_beats`, and `syslog` profiles with UTF-8 NFC + Python whitespace folding, volatile host/pod/trace stripping, and structural synthesis for empty/null/dict bodies, paired with regex-free linear-time AST evaluation (`ast_eval.py`).
- Replaced `drain3`/`jsonpickle` runtime dependencies with pure-Python stdlib-JSON `DrainMiner` and `TreeMatcher` (`drain_engine.py`), fixed Spike 001 `R10` intra-window counting and v1 pinning (`widening.py`), and enforced `PRIV-01` `<*>` PII/secret promotion and token-0 re-bucketing (`scrubber.py`).
- Proved mining parity (200,000+ `bench.ndjson` lines plus synthetic edge cases) and matching parity (204,000 `ref.ndjson` lines vs `reference.json`) against `drain3==0.9.11` with zero differences, plus mutation proof.
- Built deterministic `compile_release()` and `CompiledRelease.evaluate()` (`bundle_compiler.py`) producing byte-identical `decisions.json`, `templates.json`, `tree.json`, `masks.json`, and `schema_profiles.json` and matching `release.expected()` across all 204,000 Spike 002/004 reference events.

## Task Commits

Each task was committed atomically:

1. **Task 1: Confirm one-way raw-vault archive schema boundary (D-02)** - `f238e86` (docs)
2. **Task 2: Tracer slice — contracts, universal fingerprinter, linear AST evaluator** - `33937b9` (feat)
3. **Task 3: Pure-Python Drain engine, R10 widening lifecycle, and PRIV-01 `<*>` scrubber** - `fdb662a` (feat)
4. **Task 4: Prove pure-Python Drain engine parity with `drain3==0.9.11`** - `ce48fda` (test)
5. **Task 5: Bundle compiler (`bundle_compiler.py`, `scrubber.py` fix, `test_decision_bundle_compiler.py`)** - `c7b4a06` (feat)

## Files Created/Modified
- `src/logstashui/PipelineManager/decision_layer/__init__.py` - Package marker for deterministic control-plane module (`D-16`).
- `src/logstashui/PipelineManager/decision_layer/contracts.py` - `SinkRegistry`, `FlowDefinition`, `R-08` object_storage union, `D-01` precedence, `D-02` raw-vault rules, `DEFAULT_SCHEMA_PROFILES`.
- `src/logstashui/PipelineManager/decision_layer/fingerprint.py` - Read-only schema extractor, instance-free `source_identity`, NFC/whitespace folding, sorted fieldset hash, structural template synthesis.
- `src/logstashui/PipelineManager/decision_layer/ast_eval.py` - Linear-time AST validator and evaluator without `re`/`eval`; `False` on missing/mismatched types.
- `src/logstashui/PipelineManager/decision_layer/drain_engine.py` - Pure-Python stdlib-JSON `DrainMiner`, `TreeMatcher`, transient pre-masking, and non-empty token guards.
- `src/logstashui/PipelineManager/decision_layer/widening.py` - `WideningTracker` for `id@v1`/`id@v2` lineage, intra-window event deduplication, and risky widening pinning.
- `src/logstashui/PipelineManager/decision_layer/scrubber.py` - `PRIV-01` PII/PAN/secret `<*>` promotion, token-0 `tree.json` re-bucketing, and `min_support` singleton holding.
- `src/logstashui/PipelineManager/decision_layer/bundle_compiler.py` - Deterministic `compile_release()` and `CompiledRelease.evaluate()`.
- `tests/PipelineManager/unit/test_decision_layer_core.py` - 18 unit tests covering contracts, fingerprinting, AST, Drain, widening, and scrubber invariants.
- `tests/PipelineManager/unit/test_decision_layer_drain_parity.py` - 2 integration parity tests against `drain3==0.9.11` and 204k reference corpus.
- `tests/PipelineManager/unit/test_decision_bundle_compiler.py` - 7 unit/corpus tests for deterministic release compilation, pin/rewrite handling, scrubbing, and 204k routing parity.
- `.planning/phases/01-contract-relay-security-hot-path-release-mechanics/01-01-APPROVALS.md` - Recorded MA approval for `D-02` raw-vault requirements.

## Task 4 Mutation Proof

Reversing the tie-break order in `drain_engine.py` (`reverse_tie_break=True`) caused `test_drain_matching_parity_against_204k_reference_corpus` to fail immediately at the matching comparison:
```
AssertionError: 38163 matching differences vs drain3 reference.json (first at index (6, 2, 175))
```
Reverting the mutation restored 0 mining differences and 0 matching differences across all 204,000 reference lines (evidence recorded in `.gsd/tdd-evidence/01-01/task4-mutation-red.txt`).

## Decisions Made
- **D-02 raw-vault boundary locked:** Standard archives receive redacted payloads by default; `raw_vault` is permitted only with `trust_tier="high"`, non-empty `human_approval_id`, and exactly one `vault=True` sink.
- **Pure-Python Drain engine retained:** Parity with `drain3==0.9.11` passed with 0 differences across 200k+ mined lines and 204k matched lines, so `drain3` remains an ephemeral test-only dependency (`--with drain3==0.9.11`) and `jsonpickle` is absent at runtime.
- **Scrubber calibration:** High-entropy detection inspects RHS values on `key=value` literals (e.g. `incarnation=<token>`) and requires digit mixing or base64 `+/`, preventing false-positive scrubbing on Spike 002 CamelCase/hyphenated identifiers while catching literal secrets.

## Deviations from Plan

### Auto-fixed Issues

**1. [Rule 1 - Bug] Calibrated scrubber entropy filter and conformance sample generator for Spike 002 corpus**
- **Found during:** Task 5 (`bundle_compiler.py` verification against Spike 002 templates)
- **Issue:** Initial `_is_high_entropy_secret` flagged hyphenated/CamelCase component tokens while missing `key=value` secret suffixes, and `_synthetic_sample_for_tokens` substituted placeholder tags like `<IP>`/`<NUM>` back into raw literals when checking masked conformance.
- **Fix:** Updated `_is_high_entropy_secret` to inspect RHS of `key=value` literals and require digit or base64 `+/` mixing, and simplified `_synthetic_sample_for_tokens` to emit already-masked template tokens cleanly.
- **Files modified:** `src/logstashui/PipelineManager/decision_layer/scrubber.py`
- **Verification:** All 27 tests in `test_decision_layer_core.py`, `test_decision_bundle_compiler.py`, and `test_decision_layer_drain_parity.py` pass.
- **Committed in:** `c7b4a06` (Task 5 commit)

---

**Total deviations:** 1 auto-fixed (1 Rule 1 bug)
**Impact on plan:** Necessary to pass `PRIV-01` conformance on real Spike 002 templates without false positives. No scope creep.

## Issues Encountered
- `ruff` is not installed in the repository `.venv` (`No such file or directory`), so lint/hygiene checks were verified via pytest (`27 passed`), grep assertions (`D-02`, no `re`/`eval` in `ast_eval.py`, zero `jsonpickle` imports), and pre-commit license hooks.

## User Setup Required

None - no external service configuration required.

## Next Phase Readiness
- `PipelineManager.decision_layer` contracts, release schema (`decisions.json`, `templates.json`, `tree.json`, `masks.json`, `schema_profiles.json`), and Python reference evaluator `CompiledRelease.evaluate()` are ready for Plan `01-02` (JRuby hot-path filter, conformance suite, and `H4` benchmark) and Plan `01-03` (Ed25519 bundle signing and `LogstashAgent` relay).
- No blockers remaining for Plan `01-01`.

---
*Phase: 01-contract-relay-security-hot-path-release-mechanics*
*Completed: 2026-12-20*

## Self-Check: PASSED

All 11 created source/test files and 1 modified approval file exist on disk, all 5 task commits (`f238e86`, `33937b9`, `fdb662a`, `ce48fda`, `c7b4a06`) are ancestors of `HEAD`, and `gsd-tools check evaluation-scope --plan 01-01 --commits-only` resolved all 5 commits.
