---
phase: 01-contract-relay-security-hot-path-release-mechanics
plan: 04
subsystem: full-corpus-export-and-replay
tags: [otel-corpus, cardinality, heaps-law, widening-r10, pii-scrubber, jruby-parity]

# Dependency graph
requires:
  - phase: 01-contract-relay-security-hot-path-release-mechanics
    plan: 01
    provides: "fingerprint.py, drain_engine.py, widening.py, scrubber.py"
  - phase: 01-contract-relay-security-hot-path-release-mechanics
    plan: 02
    provides: "snapshot_route.rb, conformance.py, pipeline_render.py"
provides:
  - "Checkpoint-resumable read-only OTel exporter & bounded-memory replay CLI (bin/decision_layer_corpus_replay.py)"
  - "Full 14-day lab OTel replay proof across 29,665,099 mixed events (text, empty, structured) and 19 services"
  - "Stratified 741-event Logstash 9.5.2 JRuby parity verification (0 mismatches)"
  - "Committed counts-only summary (decision_layer_corpus_summary.json) and analysis report (01-CORPUS-REPLAY.md)"
affects: [phase-2-no-model-floor, phase-3-adjudication-privacy, phase-5-flood-protection]

actuals:
  tasks: 2
  commits: 3
  plan_head_before: 499c7344d5e94172b5f7a44b1962bd5813490935
  plan_head_after: b492505aefc1c68731badd40ce5035de99e0f26f

# Tech tracking
tech-stack:
  added: []
  patterns:
    - "PIT + search_after time-sliced export with composite service discovery and strict _count == exported_count verification"
    - "Git-worktree refusal guard ensuring raw log exports never enter any git working tree (~/.local/share/logstashui-decision-layer, mode 700)"
    - "Memoized _matches_ignored_prefix() in fingerprint.py cutting 29.67M-event replay CPU time by 10x with bit-for-bit identical output"

key-files:
  created:
    - bin/decision_layer_corpus_replay.py
    - tests/PipelineManager/unit/test_decision_corpus_replay.py
    - tests/PipelineManager/data/decision_layer_corpus_summary.json
    - .planning/phases/01-contract-relay-security-hot-path-release-mechanics/01-CORPUS-REPLAY.md
  modified:
    - src/logstashui/PipelineManager/decision_layer/fingerprint.py

key-decisions:
  - "Memoized _matches_ignored_prefix with @functools.lru_cache(maxsize=16384) in fingerprint.py after cProfile showed 72% of replay CPU spent in repeated string startswith loops; verified identical outputs and 32/32 unit tests passing."
  - "Verified full 29,665,099-record mixed OTel key boundedness: 922 unique full keys (Heaps' slope = 0.0491 over second half) and 99.9962% held-out tail hit rate."

patterns-established:
  - "Counts-only summary contract: committed corpus artifacts contain counts and service names only, enforced by unit tests and git worktree checks."

requirements-completed: [FPR-01, FPR-03, PRIV-01]

coverage:
  - id: F1
    description: "Read-only exporter preserves null, empty, structured, and text bodies plus all leaf field paths, discovers all services via composite agg, verifies exported_count == cluster_count, and refuses paths inside git working trees."
    requirement: FPR-01
    verification:
      - kind: unit
        ref: "tests/PipelineManager/unit/test_decision_corpus_replay.py#test_exporter_40_services_all_body_kinds_and_all_field_paths"
        status: pass
      - kind: unit
        ref: "tests/PipelineManager/unit/test_decision_corpus_replay.py#test_exporter_fails_on_count_mismatch_and_null_skip_mutation"
        status: pass
      - kind: unit
        ref: "tests/PipelineManager/unit/test_decision_corpus_replay.py#test_exporter_refuses_output_inside_git_working_tree"
        status: pass
    human_judgment: false
  - id: F2
    description: "Bounded-memory replay handles volatile k8s/host/trace fields, widening (R10), PII scrubbing + singleton withholding (PRIV-01), and mixed body kinds without leaking free text."
    requirement: FPR-03
    verification:
      - kind: unit
        ref: "tests/PipelineManager/unit/test_decision_corpus_replay.py#test_tracer_replay_volatile_fields_widening_scrubber_and_no_free_text"
        status: pass
      - kind: unit
        ref: "tests/PipelineManager/unit/test_decision_corpus_replay.py#test_exporter_time_slices_shard_dir_and_replay_parity"
        status: pass
    human_judgment: false
  - id: F3
    description: "Full 14-day lab OTel replay (29,665,099 records, 19 services, 50.61% empty/structured) proves bounded full-key cardinality (922 keys, Heaps' slope 0.0491), 0 empty-token/PII-detector violations, and 0/741 Logstash 9.5.2 JRuby parity mismatches."
    requirement: PRIV-01
    verification:
      - kind: unit
        ref: "tests/PipelineManager/unit/test_decision_corpus_replay.py#test_committed_corpus_summary_completeness_and_privacy"
        status: pass
    human_judgment: false

# Metrics
duration: 140min
completed: 2026-12-21
status: complete
---

# Phase 01 Plan 04: Full OTel Corpus Export, Replay & Boundedness Report Summary

**Exported and replayed all 29,665,099 records from the 14-day lab OTel window (`text`, `empty`, and `structured` bodies across 19 services), proving the full fingerprint key remains bounded at 922 unique keys (`Heaps' slope = 0.0491`, `99.9962%` held-out tail hit rate) with 0/741 JRuby parity mismatches.**

## Accomplishments
- **Exporter & Replay CLI (`bin/decision_layer_corpus_replay.py`):** Implemented time-sliced PIT + `search_after` export with composite-agg service discovery, full field-path preservation (`all_leaf_paths`), strict `_count == exported_count` checking, git-worktree refusal, bounded-memory streaming replay, and stratified JRuby parity sampling.
- **Full 14-Day Mixed OTel Replay (`29,665,099` records):**
  - Exact completeness: `cluster_count == exported_count == records_total == 29,665,099` across `19` services (`14,651,147` text, `14,398,305` empty, `615,647` structured — `50.61%` non-text).
  - Bounded cardinality: `528` `template_only`, `532` `template_plus_source`, `122` `fieldset_only`, `135` `source_plus_fieldset`, and **`922` `full_key_with_fieldset`** (`Heaps' slope = 0.0491` in the second half; `99.9850%` post-warmup hit rate; `99.9962%` held-out tail hit rate).
  - Widening (`R10`): `199` raw transitions -> `154` distinct-window widening events (`69` auto-carried, `130` forced re-decisions, `57` awaiting approval).
  - Scrubbing (`PRIV-01`): `432` raw Drain clusters -> `419` kept templates (`13` singletons withheld), `3` `high_entropy` token promotions, `0` empty-token violations, `0` detected literals remaining across `scrubber.py`'s six detectors (`email`, `ip_literal`, `luhn_pan`, `secret_prefix`, `secret_kv`, `high_entropy`).
- **Stratified Logstash 9.5.2 Parity (`parity-sample`):** `741` events across all `19` services and all `3` body kinds (`400` text, `316` empty, `25` structured) -> **`0` mismatches**.

## Task Commits
1. **Task 1: OTel corpus exporter and bounded-memory replay CLI** - `bdc8f4e` (feat)
2. **Replay optimization (`_matches_ignored_prefix` memoization)** - `fc1e48a` (perf)
3. **Task 2: 29.67M corpus summary, parity sample, and `01-CORPUS-REPLAY.md`** - `b492505` (feat)

## Verification Results
- `uv run pytest tests/PipelineManager/unit/test_decision_corpus_replay.py --no-cov -v` → **6 passed** in 2.51s (including null-skip mutation test, git-worktree guard test, and summary completeness/privacy test).
- `git status --porcelain --untracked-files=all | grep -E '\.(jsonl|ndjson)(\.gz)?$'` → empty (zero raw exports inside repo).

---
*Phase: 01-contract-relay-security-hot-path-release-mechanics*
*Completed: 2026-12-21*

## Self-Check: PASSED

All committed artifacts exist, raw corpus remains strictly in `~/.local/share/logstashui-decision-layer/`, and all 6 unit/privacy tests pass.
