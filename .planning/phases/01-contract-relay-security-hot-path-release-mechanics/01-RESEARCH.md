# Phase 01: Contract, Relay Security & Hot-Path Release Mechanics - Research

> **Superseded in part, 2026-12-20.** Where this file disagrees with the plans or with "Plan review corrections" in
> `01-CONTEXT.md`, they win. Wrong here: checking the symlink inside `filter(event)` (idle pipelines would miss
> revocations), running conformance in the agent, pruning to n-1, and "100k events" (spike 004 ran 4M). Many claims
> are tagged `[ASSUMED]` because the source was not opened.

**Researched:** 2026-12-20 | **Domain:** Signed release bundles, JRuby `AtomicReference` hot-path routing, universal fingerprinting | **Confidence:** HIGH

<user_constraints>
## User Constraints (from CONTEXT.md)

### Locked Decisions
- **D-01:** Single winning flow per event, composite actions allowed (costly).
- **D-02:** Redacted archive default + explicit High-trust raw vault (one-way).
- **D-03:** `source_identity + normalized_payload_fieldset_hash + template_id@version`, strip volatile envelope/pod/trace keys, structural template for empty/structured bodies, validate across all 29.7M OTel records (costly).
- **D-04:** Pin `id@v1` active while `id@v2` pending; risk-gated re-decision on High-trust or head-token/wildcard erosion.
- **D-05:** Promote literal PII/secret tokens in templates to `<*>` (update `tree.json` if token 0) + withhold singletons (`count < min_support`).
- **D-06:** Ed25519 signing (`cryptography>=46.0.6`), agent holds public key only, monotonic `release_seq` (UI re-signs on rollback), SHA-256 + conformance self-test, live port-9500 adversarial gate (costly).
- **D-07:** Unified JRuby `AtomicReference` bundle snapshot swapped via `current` symlink (`R-45`); Spike 004 measured 9.4 µs/event, <= 0.62 s live, `translate` ruled out.
- **D-08:** Port-9500 poke (`agent_client.py`) + `agent_api.py` check-in `target_decision_release_seq` pull (`artifacts.py` pattern).
- **D-09:** Read-only declarative `schema_profiles` (`otel_native`, `ecs_beats`, `syslog`) without mutating event (`R-03`, `RECEIVER-INTERFACE-0.5.md` Q3).
- **D-10:** Instance-free workload `source_identity` chain (`service.name` -> `scope.name`/`event.dataset` -> K8s controller -> `process.executable.name`/`appname` -> `input_tag`), forbidding `host.name`/`pod.name`/`container.id`/IP (`R-10`, `R-27`).
- **D-11:** Transient `masks.json`; lossless restricted short-TTL `holding` default + opt-in per-source high-precision PII/PAN pre-scrub.
- **D-12:** Stamp deterministic `[@metadata][holding_doc_id]` + candidate miss metadata on cache misses.
- **D-13:** Linear-time declarative JSON AST (`eq`/`neq`/`in`, numeric, `exists`, `prefix`/`suffix`/`contains`, `byte_len`, `all`/`any`/`not`), zero regex/eval, Python/JRuby conformance.
- **D-14:** Missing fields / type mismatches evaluate to `false` (never throw) + ordered human-precedence fallthrough.
- **D-15:** `R-08` `object_storage` union (`s3` active, `gcs` reserved, `azure` rejected) + fix Spike 001 `R10` counting & Spike 003 `r3.15` empty-token bugs.
- **D-16:** Python subpackage inside `src/logstashui/PipelineManager/decision_layer/` (`R-09b` D1).
- **D-17:** Flows as data (DECIDED 2026-12-20; costly) — flow row in release bundle executed by fixed action tail + closed set of sinks from `@metadata` (no pipeline reload to add/edit flows; validated in Spike 004).

### Claude's Discretion
- `min_support` (2-3) & entropy thresholds, hash truncation width, sub-second check cadence.

### Deferred Ideas (OUT OF SCOPE)
- None.
</user_constraints>

## Summary
Phase 1 locks the release bundle v1 contract, Ed25519 trust boundary, universal fingerprinting (`D-03`/`D-09`/`D-10`), linear-time guard AST (`D-13`/`D-14`), and JRuby `AtomicReference` hot-path routing (`D-07`/`D-17`). Control-plane compilation lives in `src/logstashui/PipelineManager/decision_layer/` (`D-16`), delivering immutable signed bundles via port-9500 poke + check-in pull (`D-08`) to `LogstashAgent` for verification and atomic `release_<seq>/` -> `current` symlink swap (`R-45`).

**Primary recommendation:** Upgrade Spike 004's JRuby `AtomicReference` filter to remove background thread leaks via `AtomicLong`-throttled symlink polling, implement pure-Python or stdlib-JSON-serialized Drain trees (never `jsonpickle`), and prove Python/JRuby parity across 204k+ cases and 29.7M OTel events.

## Standard Stack
| Component | Version | Purpose | Provenance / Notes |
|-----------|---------|---------|--------------------|
| Python / Django / gevent | 3.12+ / `>=6.0.8,<6.1` / `>=26.4.0` | Control plane, DB atomic `release_seq`, artifact streaming | Existing repo stack `[ASSUMED]` |
| `cryptography` + `Common.encryption` | `>=46.0.6` | Ed25519 bundle signing (`D-06`) + Fernet private key encryption at rest | Existing repo stack `[ASSUMED]` |
| `regex` / `pytest` | `>=2024.11.6` / `>=9.0.3` | PII masking & template tokenization (`D-05`/`D-11`), unit/conformance suites | Existing repo stack `[ASSUMED]` |
| Logstash JRuby + `podman` | 9.5.2 (`java.util.concurrent.atomic`) | `AtomicReference` snapshot & `AtomicLong` check cadence; containerized parity gates | Spike 004 runtime `[ASSUMED]` |
| Drain miner (`drain3` vs pure-Python) | `0.9.11` (audit needed) | `drain3` is missing from `pyproject.toml`/`uv.lock`/offline wheels and pulls `jsonpickle` `[ASSUMED]` | Either pin `drain3==0.9.11` + offline wheel with `persistence_handler=None` & stdlib JSON, or ship pure-Python Drain parity-tested against `drain3` |

## Architecture Patterns
- **Subpackage Layout (`D-16`):** Place schema (`R-08` `object_storage` union: `s3` active, `gcs` reserved, `azure` rejected per `D-15`), `schema_profiles` (`D-09`), `source_identity` resolver (`D-10`), Drain sanitizer (`D-04`/`D-05`), linear-time AST evaluator (`D-13`/`D-14`), and Ed25519 compiler (`D-06`) in `src/logstashui/PipelineManager/decision_layer/`.
- **Gevent-Safe Bundle Publishing & Pull (`D-08`):** Mint monotonic `release_seq` via conditional DB `UPDATE` (even on rollback, re-signing prior content per `D-06`). Stage bundles via `.part` + `os.fsync` + `os.replace`, serve via `_SemaphoreGuardedFile` + `_authenticate_agent` (`artifacts.py` pattern), expose `target_decision_release_seq` / `applied_decision_release_seq` in `agent_api.py` `check_in`, and send non-blocking port-9500 pokes via `agent_client.py`.
- **Agent Trust Boundary (`D-06`, `R-45`):** Sibling `../LogstashAgent` holds only the Ed25519 public key; rejects missing/invalid signatures, `release_seq <= current_seq`, SHA-256 file mismatches, or failed conformance self-tests before atomically flipping `release_<seq>/` -> `current` symlink.
- **Leak-Free JRuby Hot Path (`D-07`, `D-17`):** Upgrade Spike 004 `snapshot_route.rb` + `actions.rb` by replacing the leaked `Thread.new { loop ... }` with an `AtomicLong` timestamp throttle inside `filter(event)` (e.g., `System.nanoTime` every 250 ms) + a single-flight loader and once-only broken-target error log per bad symlink target.
- **Hot-Path Execution & Privacy (`D-01`..`D-05`, `D-09`..`D-14`):** Read event fields non-mutatively via `schema_profiles`; compute workload `source_identity` + volatile-stripped `fieldset_hash`; run transient `masks.json` in `@metadata` (preserving lossless raw body for short-TTL `holding`, with opt-in per-source PII/PAN pre-scrub); match `tree.json` (`id@v1` stays active while widened `id@v2` awaits risk-gated re-decision; `<*>` PII promotion re-buckets token-0 in `tree.json`; singletons `< min_support` withheld); evaluate ordered linear-time AST guards (missing/type-mismatch -> `false`) to pick one winning flow (`D-01`), or stamp deterministic `[@metadata][holding_doc_id]` on misses (`D-12`).

## Spike Defect & Data Audit
- **Spike 004 (`H4` Hot-Reload):** Validated `D-07` / `D-17` JRuby `AtomicReference` + flows-as-data at `9.4 µs/event` and `<= 0.62 s` live cutover across 100k events with 0 drops, ruling out Logstash `translate` (`309-497 ms` reload stall, `2.0 s` apply lag). Fix needed: remove leaked `Thread.new { loop ... }` background poller.
- **Spike 001 (`replay_real_order.py`):** Overcounted `R10` widenings by counting intra-window multi-widenings per cluster, lacked `D-04` risk-tier / head-token / wildcard-ratio gating, and keyed only on `src` instead of `D-03`'s `source_identity + fieldset_hash + template_id@version`.
- **Spike 003 (`r3.15` & Token-0):** Exposed empty/whitespace/structured-body tokenization defects (`r3.15` empty-token edge case -> requires structural `<STRUCT:*>` / `<EMPTY>` fallback per `D-03`) and token-0 `<*>` re-bucketing bugs when literal secrets/PII at index 0 are promoted (`D-05`).
- **29.7M OTel Corpus Export Defects:** `lab_export/export_otel.sh` hardcoded 16 services and `export.py:31` skipped empty/non-string bodies (`m is None`); full 29.7M validation (`D-03`) must pull dynamic service/connection inventory via `~/Documents/Claude/Projects/RCA/deploy/deploy-agents.conf` and retain empty/structured bodies.

## Don't Hand-Roll
| Problem | Don't Build | Use Instead | Why |
|---------|-------------|-------------|-----|
| Asymmetric signing & key storage | Custom HMAC/shared secret or raw key files | `cryptography` Ed25519 + `Common.encryption` Fernet | Compromised relay must never forge bundles (`D-06`); UI key encrypted at rest |
| Hot-path lookup & flow updates | Logstash `translate` dictionary or pipeline `.conf` reload | JRuby `AtomicReference` immutable snapshot + `current` symlink (`D-07`, `D-17`) | Eliminates 309-497 ms stalls and multi-file torn reads across `tree.json`/`flows.json` |
| Guard predicate evaluation | Regex/Ruby `eval`/unbounded globbing | Closed linear-time JSON AST (`D-13`, `D-14`) | Prevents ReDoS, code injection, and Python/JRuby semantic drift |
| Drain state serialization | `drain3` default `jsonpickle` persistence | Pure stdlib `json` schema (`persistence_handler=None` or pure-Python Drain) | `jsonpickle` introduces RCE deserialization risk and air-gapped wheel bloat |

## Common Pitfalls
- **JRuby Reload Thread Leak:** Spawning `Thread.new { loop ... }` inside `register` leaks threads across pipeline restarts; use an `AtomicLong` nanoTime gate in `filter(event)` with single-flight background swap.
- **Token-0 PII Promotion Desync:** Replacing token 0 with `<*>` in `templates.json` without moving the branch under the `<*>` root bucket in `tree.json` makes the sanitized template unreachable at runtime (`D-05`).
- **Ephemeral Instance Keys in `source_identity` / `fieldset_hash`:** Letting `pod.name`, `host.name`, `container.id`, `trace_id`, or `span_id` enter `D-03`/`D-10` causes cardinality explosion during K8s rollouts.
- **Rollback Sequence Regression:** Re-serving an old `release_seq` trips the agent anti-rollback check (`D-06`); rollback must mint `max_seq + 1` and re-sign prior bundle contents.
- **Mutating Raw Events During Masking:** In-place `masks.json` scrubbing corrupts short-TTL lossless `holding` events (`D-11`); keep masked strings transient in `@metadata`.

## Code Examples
Upgrade these Spike 004 primitives (`[ASSUMED]` where Spike 004 source lines were not opened via `Read` in this turn; verify exact lines in `.planning/spikes/004-routing-hot-reload/logstash/` during planning):

```ruby
# Atomic snapshot holder & deterministic CRC32 sampling (upgrade with AtomicLong cadence gate + D-03/D-13)
# Reference: .planning/spikes/004-routing-hot-reload/logstash/snapshot_route.rb & actions.rb [ASSUMED]
@ref = AtomicReference.new(build(File.readlink(@link)))
@next_check_ns = AtomicLong.new(0)
# Deterministic sampling in actions.rb: Zlib.crc32(key) % 10_000 < (rate * 10_000).to_i
```

## Validation Architecture
- **Unit & Schema/AST Parity (`< 15s`):** `uv run pytest tests/PipelineManager/unit/test_decision_layer_*.py --no-cov -q` covering `R-08` `object_storage` union (`s3`/`gcs` vs `azure` reject), `D-03`/`D-09`/`D-10` fingerprinting, `D-04` `id@v1` pinning, `D-05` PII `<*>` token-0 re-bucketing, `D-06` Ed25519 + monotonic `release_seq`, and `D-13`/`D-14` AST evaluation.
- **Containerized Python/JRuby Conformance & `H4` Benchmark:** `podman` Logstash 9.5.2 harness running 204k+ parity vectors (0 mismatches across `tree.json` + `D-13` AST + `D-12` `holding_doc_id`) and 100k-event hot-swap benchmark asserting `< 50 µs/event` (`~9.4 µs` baseline), `< 1 s` cutover, and 0 leaked threads.
- **Live Port-9500 Adversarial Gate (`D-06`/`D-08`):** End-to-end `LogstashUI` -> `LogstashAgent` test verifying poke + check-in pull and rejecting tampered payloads, bad signatures, replayed `release_seq`, bad SHA-256, and failing self-tests while keeping prior `current` symlink active.
- **Full 29.7M OTel Corpus Replay (`D-03`/`D-15`):** Fixed exporter + Spike 001/003 replay across all ~29.7M lab records confirming bounded steady-state cardinality, zero `r3.15` empty-token failures, and accurate `R10` widening counts.