# Phase 1: Contract, Relay Security & Hot-Path Release Mechanics - Discussion Log

> **Audit trail only.** Do not use as input to planning, research, or execution agents.
> Decisions are captured in CONTEXT.md — this log preserves the alternatives considered.

**Date:** 2026-12-19
**Phase:** 01-Contract, Relay Security & Hot-Path Release Mechanics
**Areas discussed:** Flow & archive contract (Q1, Q2), Structured keys & R10 widening (Q3), Template PII & bundle signing (Q5, R9), Atomic hot-reload mechanics (H4), Receiver schema profiles & source ID, Cache-miss privacy vs lossless replay, Hot-path value-condition AST engine, R-08 archive targets & R10/matcher bugs

---

## Area 1: Flow & Archive Contract (`Q1`, `Q2`)

### Q1: Single winning flow vs. multi-flow fan-out

| Option | Description | Selected |
|--------|-------------|----------|
| Single flow (composite allowed) | 1 winning flow per event (resolved by human order + value conditions; no `clone`). A flow definition itself may declare composite actions (e.g., `redact` + ES + S3). | ✓ |
| Strict single flow, single sink | 1 winning flow and strictly 1 output sink per flow (no multi-sink flows; teeing only at raw Logstash output layer). | |
| Multi-flow fan-out (`clone`) | Multiple independent flows can match one event and execute concurrently via Logstash `clone` + per-clone routing. | |

**User's choice:** Single flow (composite allowed)
**Notes:** Avoids hot-path Java `Event` deep-copy churn from `clone` and avoids blocking `pipeline`-to-`pipeline` fan-out queues while still supporting "redact then write to ES + archive".

### Q2: S3 archive payload privacy policy

| Option | Description | Selected |
|--------|-------------|----------|
| Redacted default + explicit raw vault | Archive receives redacted payloads by default (no accidental PII in S3); raw S3 archival requires an explicit High-trust human-approved vault flow. | ✓ |
| Always redacted in S3 | Hard invariant: S3 archive always runs after baseline + flow redaction; raw unredacted PII is never written to S3. | |
| Always raw in S3 (universal recovery) | S3 archive captures raw unredacted events before drop/redaction as a universal rollback safety net. | |

**User's choice:** Redacted default + explicit raw vault

---

## Area 2: Structured Keys & `R10` Template Widening (`Q3`)

### FPR-01: Structured attributes & 50.8% empty/structured OTel records

| Option | Description | Selected |
|--------|-------------|----------|
| Normalized payload keys + 29.7M replay | Strip volatile envelope/pod/trace keys, use `event.name`/action/logger + JSON shape when body is empty, hash normalized payload attribute keys, and verify on all 29.7M OTel records in Phase 1. | ✓ |
| Text-only key when body present | Use `source_id + template_id` ONLY when text body >=3 tokens; fall back to discriminator + payload keyset hash only for empty/short/JSON bodies. | |
| Strict full keyset hash | Hash the full sorted non-timestamp keyset on every event with minimal stripping. | |

**User's choice:** Normalized payload keys + 29.7M replay

### Q3 (`R10`): Drain3 template generalization behavior

| Option | Description | Selected |
|--------|-------------|----------|
| Pin v1 + risk-gated re-decision | Keep `v1` active on nodes while `v2` is pending; always re-decide High-trust (`drop`/`sample`) or head-token/wildcard-ratio erosion, auto-carry benign tail-slot widenings on non-lossy flows. | ✓ |
| Pin v1 + re-decide every widening | Keep `v1` active on nodes while `v2` is pending; require a fresh decision on EVERY template generalization regardless of flow tier. | |
| In-place ID + wildcard cap only | Stable template ID in key (no version); inherit existing flow decision automatically unless template wildcard ratio exceeds a hard cap. | |

**User's choice:** Pin v1 + risk-gated re-decision

---

## Area 3: Template PII & Bundle Signing (`Q5`, `R9`)

### Q5 (`PRIV-01`): Literal PII/secrets inside mined Drain3 templates

| Option | Description | Selected |
|--------|-------------|----------|
| Wildcard `<*>` promotion + singleton hold | Promote high-entropy/secret/PII literal tokens to Drain3 `<*>` (updating `tree.json`) AND withhold singleton (`count < min_support`) templates from auto-release unless manually pinned. | ✓ |
| Wildcard `<*>` promotion only | Promote high-entropy/secret/PII literal tokens to `<*>` before bundle export, without a minimum occurrence hold. | |
| Quarantine flagged templates for human | Quarantine any template failing PII/entropy scan into human review queue instead of auto-promoting tokens to `<*>`. | |

**User's choice:** Wildcard `<*>` promotion + singleton hold

### R9 (`SEC-01/02`): Bundle signing and anti-tamper contract

| Option | Description | Selected |
|--------|-------------|----------|
| Ed25519 + anti-rollback + live 9500 gate | Ed25519 asymmetric signing (agent holds public key only) + monotonic `release_seq` anti-rollback + live port-9500 adversarial tests against docker/smoke `LogstashAgent`. | ✓ |
| Ed25519 (re-signing not required on rollback) | Ed25519 signing + manifest SHA-256 verification without strict monotonic `release_seq`. | |
| Per-agent HMAC-SHA256 + live 9500 gate | HMAC-SHA256 using existing per-connection `agent_inbound_key` / `LOGSTASH_AGENT_API_KEY` + live port-9500 tests. | |

**User's choice:** Ed25519 + anti-rollback + live 9500 gate

---

## Area 4: Atomic Hot-Reload & Delivery Mechanics (`H4`)

### H4 (`SEC-03`): Unified JRuby snapshot vs. separate Logstash `translate` filter

| Option | Description | Selected |
|--------|-------------|----------|
| Unified AtomicReference snapshot (bench vs translate) | Unified JRuby `AtomicReference` snapshot (`{masks, tree, templates, decisions}` swapped atomically from symlinked release dir; 0ms worker lock, zero version skew). Benchmark vs `translate` in `H4` to confirm. | ✓ |
| Two-stage JRuby + translate plugin | Keep two-stage JRuby matcher + Logstash `translate` plugin, adding mtime hot-reload to `template_match.rb` and tolerating brief `refresh_interval` skew. | |
| Unified AtomicReference only (drop translate) | Skip `translate` benchmark completely; commit directly to unified JRuby `AtomicReference` snapshot. | |

**User's choice:** Unified AtomicReference snapshot (bench vs translate)

### Fleet delivery transport (`LogstashUI` → `LogstashAgent`)

| Option | Description | Selected |
|--------|-------------|----------|
| Poke + check-in pull (`artifacts.py` pattern) | Hybrid: UI signs once, sends lightweight port-9500 poke for immediate `<1s` pull, AND includes target `release_seq` in periodic check-ins so offline/NAT agents self-heal. | ✓ |
| Direct UI push to port 9500 | Direct UI → Agent port-9500 push upload of the signed bundle tarball on release. | |
| Check-in pull only | Agents discover and pull new bundles only on their periodic check-in tick. | |

**User's choice:** Poke + check-in pull (`artifacts.py` pattern)

---

## Area 5: Receiver Schema Profiles & Source Identity (`RECEIVER-INTERFACE` Q3, `R-03`, `R-27`)

### Insulating against pending OTel receiver shape and multi-input differences

| Option | Description | Selected |
|--------|-------------|----------|
| Read-only bundle `schema_profiles` | Declarative `schema_profiles` in the signed bundle (`otel_native`, `ecs_beats`, `syslog`) that read event fields in place without mutating outgoing OTel/ECS event structure (protects `R-03`). | ✓ |
| Pre-filter copy to `@metadata[canonical]` | Dedicated input-normalizer stage copying fields into `[@metadata][canonical]` before fingerprinter runs. | |
| ECS-only until Aaron answers Q3 | Target ECS field paths only in Phase 1 and defer OTel-native field probing until Aaron replies to `RECEIVER-INTERFACE-0.5.md` Q3. | |

**User's choice:** Read-only bundle `schema_profiles`

### Source identity resolution under `R-27` without 50-host multiplication

| Option | Description | Selected |
|--------|-------------|----------|
| Instance-free workload fallback chain | Ordered workload chain: `service.name` → `scope.name`/`event.dataset` → K8s workload (`deployment`/`daemonset`/`statefulset`) → `process.executable.name`/`appname` → `input_tag`. Never `host`/`pod`/IP. | ✓ |
| Static input/pipeline tag only | Require explicit `input_tag` / pipeline source label configured per Logstash input. | |
| Workload chain with `host.name` last resort | Allow `host.name` fallback as last resort when all workload/process identifiers are missing. | |

**User's choice:** Instance-free workload fallback chain

---

## Area 6: Cache-Miss Privacy vs. Lossless Holding Replay (`r3.6` vs. `ADR-06`, `R-03`)

### Cache-miss storage & scrubbing policy

| Option | Description | Selected |
|--------|-------------|----------|
| Lossless restricted holding + opt-in pre-scrub | Default lossless raw event in restricted/short-TTL `holding` (redact on UI sample read, EIS egress, and flow replay), plus optional per-source hot-path high-precision PII/PAN pre-scrubbing. | ✓ |
| Always scrub high-precision PAN/secrets only | Always scrub high-precision secrets/PANs (Luhn card numbers, API/Bearer tokens) across body & attributes before `holding`, leaving generic numbers/UUIDs/IPs unmutated. | |
| Strictly lossless raw holding always | Never mutate miss events on the hot path; rely strictly on `holding` index RBAC, short ILM TTL, and replay-time redaction. | |

**User's choice:** Lossless restricted holding + opt-in pre-scrub

### Hot-path deterministic `holding` document IDs and miss metadata

| Option | Description | Selected |
|--------|-------------|----------|
| Stamp deterministic `holding_doc_id` + miss meta | Hot-path filter stamps deterministic `[@metadata][holding_doc_id]` + candidate normalized keyset/source metadata on every miss so ES `holding` writes & Phase 2 replay deletes are idempotent. | ✓ |
| ES auto-ID (defer ID logic to Phase 2) | Let Elasticsearch auto-generate `_id` on `holding` ingest and defer deduplication/replay ID tracking to Phase 2. | |

**User's choice:** Stamp deterministic `holding_doc_id` + miss meta

---

## Area 7: Hot-Path Value-Condition AST Engine (`ADR-03`, `FLOW-01`, `Q7`)

### Allowed hot-path predicate operators

| Option | Description | Selected |
|--------|-------------|----------|
| Linear-time AST (no regex/eval) | Linear-time operators only (`eq`/`neq`/`in`, numeric comparisons, `exists`, `prefix`/`suffix`/`contains`, `byte_len` bounds, `all`/`any`/`not`) — zero regex/eval on value conditions, 100% Python/JRuby conformance. | ✓ |
| Linear-time AST + validated ASCII regex | Linear-time AST plus pre-validated ASCII/bounded regex operator. | |
| Generated Logstash `.conf` conditionals | Compile value conditions into generated Logstash `.conf` filter conditionals (requires pipeline reload on condition changes). | |

**User's choice:** Linear-time AST (no regex/eval)

### Missing fields, type mismatches, and unmatched branches

| Option | Description | Selected |
|--------|-------------|----------|
| False on type mismatch + ordered fallthrough | Type mismatches evaluate to `false` (never throw); ordered rules fall through human flow precedence to an explicit fallback flow (or `holding` if only conditional flows were assigned). | ✓ |
| Type mismatch forces holding miss | Route any type mismatch on a value condition directly to `holding` as an anomaly/schema-change miss. | |

**User's choice:** False on type mismatch + ordered fallthrough

---

## Area 8: `R-08` Archive Targets, Spike Bug Remediation & Django Module Placement (`R-08`, `R-09b`)

### Object-storage providers (`R-08`) and Spike 001/003 bug fixes

| Option | Description | Selected |
|--------|-------------|----------|
| Provider union (R-08) + fix R10/token bugs | Provider-tagged `object_storage` union (`s3` active, `gcs` schema-reserved, `azure` rejected per `R-08`) + audit/fix Spike 001 `R10` counting & `r3.15` empty-token bugs with regression tests in Phase 1. | ✓ |
| S3-only schema v1 + fix R10/token bugs | Hardcode S3-only sink fields in `FLOW-01` v1 + fix `R10` counting & empty-token bugs in Phase 1. | |

**User's choice:** Provider union (R-08) + fix R10/token bugs

### Python package location inside `src/logstashui/`

| Option | Description | Selected |
|--------|-------------|----------|
| Inside `PipelineManager/` (per R-09b D1) | Subpackage inside `PipelineManager/` (e.g., `PipelineManager/decision_layer/`) alongside `artifacts.py` and `agent_api.py`, aligning directly with `OTEL-RULINGS` `R-09b` D1. | ✓ |
| Standalone `DecisionLayer/` Django app | New standalone Django app `src/logstashui/DecisionLayer/` for models/fingerprinting/UI, delegating only agent transport to `PipelineManager/`. | |

**User's choice:** Inside `PipelineManager/` (per R-09b D1)

---

## Claude's Discretion

- Configurable default constants for `min_support` singleton hold (e.g., 2–3 events) and token entropy/PII heuristics (`D-05`).
- Hash truncation width for `normalized_payload_fieldset_hash` and `holding_doc_id`.
- Exact sub-second stat/check cadence inside the JRuby `AtomicReference` refresh wrapper (`D-07`).

## Deferred Ideas

- None — all surfaced items resolved directly into Phase 1 contracts or already sit cleanly in Phases 2–5 of `ROADMAP.md`.

---

*Phase: 01-contract-relay-security-hot-path-release-mechanics*
*Discussion log generated: 2026-12-19*
