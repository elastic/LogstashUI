# Roadmap: LogstashUI Intent Decision Layer

## Overview

Following **ADR-04** (boundary-finding progression), this roadmap proves every unverified mechanical, security, and privacy boundary from the hot path outward before coupling operations to off-path LLM automation. **Phase 1** resolves the foundational flow and universal fingerprinting contracts (`Q1`–`Q3`, `Q5`, plus the 50.8% empty/structured OTel record gap) while empirically proving `LogstashAgent` relay security (`R9`) and 10k–100k-row hot-reload mechanics (`H4`). **Phase 2** delivers a standalone, shippable **deterministic no-model floor** in `LogstashUI`—human flow authoring, manual fingerprint assignment, `sensitive_where` redaction, trust-tier gates, and idempotent holding-stream replay—so regulated or air-gapped estates gain full value with zero EIS dependency. **Phase 3** resolves `H3` evaluation fragility (`23/64 unsure` labels, held-out split before retention expiry) and locks fail-closed `us-east-1` pre-egress PII scrubbing. **Phase 4** layers calibrated off-path Elastic Inference Service (EIS) flow classification and sibling fingerprint grouping (`Q4`, `Q6`) onto the proven floor. **Phase 5** hardens pilot operations against cold-start onboarding bursts (`H1b`), non-converging high-variety sources (`R8`), adversarial log flooding (`Q7`), and cross-input OTLP/Filebeat parity (`H5`, `Q8`).

## Phases

- [x] **Phase 1: Contract, Relay Security & Hot-Path Release Mechanics** - Lock flow/fingerprint/widening contracts (including structured/bodyless OTel logs and literal template PII scrubbing) and prove signed `LogstashAgent` delivery + 10k–100k-row hot reload (`R9`, `H4`) (completed 2026-12-21)
- [ ] **Phase 2: Deterministic No-Model Floor & Holding-Stream Lifecycle** - Deliver end-to-end human flow authoring, manual fingerprint assignment, `sensitive_where` redaction/archival, trust-tier governance, and idempotent holding-stream replay in `LogstashUI`
- [ ] **Phase 3: Ground-Truth Adjudication & Fail-Closed Egress Privacy** - Adjudicate `H3` benchmark labels into a frozen held-out evaluation split and enforce fail-closed template/sample redaction plus `us-east-1` EIS opt-in gating
- [ ] **Phase 4: Calibrated Off-Path EIS Classification & Sibling Grouping** - Automate off-path fingerprint-to-flow recommendations via calibrated non-reasoning EIS models and bulk sibling fingerprint grouping in `LogstashUI`
- [ ] **Phase 5: Pilot Resilience, Flood Protection & Cross-Input Parity** - Add cold-start batch onboarding, Heaps-law high-variety source fallback, adversarial flood circuit breakers, and cross-input OTLP + Filebeat pilot verification

## Phase Details

### Phase 1: Contract, Relay Security & Hot-Path Release Mechanics
**Goal**: Operators and Logstash nodes share a cryptographically verified, zero-downtime artifact release pipeline and a universal event-kind fingerprint contract that safely handles both unstructured text and structured/bodyless OTel records at microsecond hot-path latency.
**Depends on**: Nothing (first phase; `/gsd:discuss-phase 1` resolves `Q1`, `Q2`, `Q3`/`R10`, `Q5` template privacy, structured OTel keys, `H4`, and `R9`)
**Requirements**: SEC-01, SEC-02, SEC-03, FPR-01, FPR-02, FPR-03, PRIV-01, FLOW-01
**Success Criteria** (what must be TRUE):
  1. Live adversarial security checks against `LogstashAgent` port 9500 confirm unauthenticated requests, path-traversal payloads, and unsigned or tampered decision bundles are rejected before touching disk (`R9`).
  2. Deploying an updated signed bundle (frozen Drain tree, masks, conformance suite, and 10k–100k flow decisions) updates active Logstash 9.5+ worker routing in `< 1s`, with or without traffic, with zero pipeline restart, match and lookup `<= 10.7 µs/event`, `<= 10%` throughput loss, and 100% Python-to-JRuby conformance (`H2`, `H4`). Every routed event reaches the sink its flow names.
  3. Replaying mixed OTel logs—including the 50.8% empty/structured-body records skipped in Spike 001—produces deterministic `source identity + normalized field-set hash + template id` keys without optional-attribute cardinality explosion.
  4. Newly mined Drain3 templates containing ungeneralized literal PII/secrets are scrubbed or quarantined prior to bundle compilation (`Q5`), and template generalizations follow an explicit widening policy (`R10`/`Q3`) that blocks silent drift into destructive flows.
**Plans**: 4/4 plans complete

Plans:
- [x] 01-01-PLAN.md — (wave 1) Contracts and flow-row shape, fingerprinter, condition AST, Drain engine proven equal to `drain3`, `R10` widening, `PRIV-01` scrubber, release compiler. Needs MA's `D-02` approval
- [x] 01-02-PLAN.md — (wave 2) Hot-path filter, action tail and rendered outputs, holding ids, guarded reload, Python/JRuby conformance, `H4` benchmark (`FPR-02`, `SEC-03`)
- [x] 01-03-PLAN.md — (wave 3) Ed25519 signing, `release_seq`, pinned key, agent verification and live-state reporting, live port-9500 adversarial suite (`SEC-01`, `SEC-02`). Agent work in a new worktree from LogstashAgent main
- [x] 01-04-PLAN.md — (wave 3) Full OTel corpus export and replay, empty and structured bodies included (`FPR-01`, `FPR-03`, `PRIV-01`)

### Phase 2: Deterministic No-Model Floor & Holding-Stream Lifecycle
**Goal**: Operators can run the complete intent decision layer in production without any AI model—authoring flows, discovering held event kinds, manually assigning fingerprints under trust-tier and anti-spoofing rules, executing targeted attribute/body redaction, and replaying held events idempotently.
**Depends on**: Phase 1
**Requirements**: FLOW-02, FLOW-03, PRIV-02, HOLD-01, HOLD-02, HOLD-03, GOV-01, GOV-02
**Success Criteria** (what must be TRUE):
  1. Operators can create, order, and edit named flows with natural-language descriptions, value conditions, `sensitive_where` redaction targets (attribute vs. body), and S3 archive semantics through `LogstashUI` views and forms without writing raw Logstash filter code.
  2. Cache-miss events on Logstash route to the Elasticsearch holding data stream with zero hot-path network callouts or blocking pipeline queues, appear deduplicated by fingerprint in `LogstashUI`, and can be manually assigned to a flow when EIS is completely offline (`ADR-04`).
  3. Once a signed bundle activates on target nodes, `LogstashUI` replays held events to their governed destination (applying attribute/body redaction on `checkout:1`, `email:1`, `payment:1`, `payment:2`) and deletes processed holding documents idempotently via deterministic IDs without duplicate delivery on retry.
  4. Medium-trust assignments (`redact`, restricted route) run in non-mutating shadow mode until verified, while High-trust lossy assignments (`drop`, `sample`, shortened retention) cannot activate without explicit human approval and spoofing-resistant value-condition predicates (`GOV-01`, `GOV-02`).
**Plans**: TBD
**UI hint**: yes

### Phase 3: Ground-Truth Adjudication & Fail-Closed Egress Privacy
**Goal**: Model classification is gated behind an adjudicated, leak-free ground-truth benchmark and a fail-closed privacy/residency boundary that guarantees no unredacted customer PII or unauthorized regional traffic ever reaches AWS `us-east-1` EIS endpoints.
**Depends on**: Phase 2
**Requirements**: EVAL-01, EVAL-02, PRIV-03, PRIV-04
**Success Criteria** (what must be TRUE):
  1. An adjudicated benchmark dataset resolves Spike 003's 23/64 `unsure` labels and universal misses (`cart:1`, `currency:1`, `kafka:17`), incorporates structured/bodyless OTel records and multi-example payloads, and locks a stratified calibration vs. held-out test split (`Q4`).
  2. The automated evaluation harness scores any candidate prompt or model against the frozen held-out split for overall flow agreement, 100% ground-truth attribute-sensitivity recall (`ADR-06`), and repeated-call stability without test-set leakage.
  3. Outbound EIS classification payloads pass through a deterministic fail-closed scrubber covering both attribute/body samples and literal template tokens—aborting egress and falling back to manual `LogstashUI` queuing if redaction fails or encounters unmasked sensitive patterns (`Q5`).
  4. Operators must explicitly enable `us-east-1` EIS egress and pass endpoint/entitlement validation in `LogstashUI` settings before any off-path inference job can transmit data outside the cluster.
**Plans**: TBD
**UI hint**: yes

### Phase 4: Calibrated Off-Path EIS Classification & Sibling Grouping
**Goal**: Undecided fingerprints are automatically classified off-path into human-authored flows by a calibrated, cost-bounded EIS pipeline that handles attribute-held sensitivity, suppresses borderline model jitter, and consolidates sibling template explosions for rapid operator review.
**Depends on**: Phase 3
**Requirements**: EIS-01, EIS-02, EIS-03, EIS-04
**Success Criteria** (what must be TRUE):
  1. The off-path classification worker assembles sanitized templates, field-set schemas, and redacted attribute/body samples (`ADR-06`) and classifies queued fingerprints asynchronously via non-reasoning/non-pro EIS endpoints within rate limits (600 req/min, 6M tok/min per `ADR-05`).
  2. The calibrated decision gate passes the adjudicated held-out accuracy and security sensitivity bars, stabilizes borderline 0.33–0.67 score variance, and automatically routes low-confidence or High-trust candidates into `LogstashUI`'s human approval queue (`Q4`).
  3. Structurally fragmented sibling fingerprints from the same service behavior (such as `product-reviews`'s 89 fingerprints) are grouped into coherent review clusters in `LogstashUI` so operators can inspect, approve, or override flow bindings in bulk (`Q6`).
**Plans**: TBD
**UI hint**: yes

### Phase 5: Pilot Resilience, Flood Protection & Cross-Input Parity
**Goal**: The complete system withstands real-world pilot stressors—cold-start source onboarding bursts, non-converging script logs, hostile template flooding, and mixed OTLP + Filebeat ingestion—without degrading Elasticsearch holding health, Logstash throughput, or EIS quotas.
**Depends on**: Phase 4
**Requirements**: OPS-01, OPS-02, OPS-03, OPS-04
**Success Criteria** (what must be TRUE):
  1. Connecting a brand-new noisy log source triggers batch onboarding mode (`H1b`), accumulating initial template discovery and releasing consolidated decision bundles rather than thrashing per-hour dictionary reloads or EIS queues.
  2. Non-converging high-variety sources (rolling Heaps' exponent / permanent miss tail exceeding threshold, such as `package_script_service`) are automatically flagged in `LogstashUI` and switched to a source-level default flow policy (`R8`).
  3. Injecting an adversarial flood of unique or malformed log lines trips per-source fingerprint quotas, holding-stream write/delete circuit breakers, and EIS budget caps while keeping existing cached Logstash hot-path flows unaffected (`Q7`).
  4. Identical application events ingested simultaneously via OTLP logs and Filebeat/syslog normalize to consistent flow enforcement, attribute redaction, and holding-stream replay across the pilot acceptance suite (`H5`, `Q8`).
**Plans**: TBD
**UI hint**: yes

## Progress

**Execution Order:**
Phases execute sequentially: 1 → 2 → 3 → 4 → 5

| Phase | Plans Complete | Status | Completed |
|-------|----------------|--------|-----------|
| 1. Contract, Relay Security & Hot-Path Release Mechanics | 4/4 | Complete | 2026-12-21 |
| 2. Deterministic No-Model Floor & Holding-Stream Lifecycle | 0/TBD | Not started | - |
| 3. Ground-Truth Adjudication & Fail-Closed Egress Privacy | 0/TBD | Not started | - |
| 4. Calibrated Off-Path EIS Classification & Sibling Grouping | 0/TBD | Not started | - |
| 5. Pilot Resilience, Flood Protection & Cross-Input Parity | 0/TBD | Not started | - |
