# Requirements: LogstashUI Intent Decision Layer

**Defined:** 2026-12-19
**Core Value:** Decide data-handling once per event kind—never once per event—at full Logstash wire speed with zero hot-path network calls, anchored on a deterministic no-model floor.

## v1 Requirements

### Security & Hot-Path Release Mechanics (`SEC`)

- [x] **SEC-01**: Live security verification suite confirms `LogstashAgent` port 9500 authentication and path-traversal protections (`LogstashAgent#11` / `LogstashUI#218`) reject unauthenticated requests, replay tampering, and out-of-directory writes (`R9`).
- [x] **SEC-02**: `LogstashUI` cryptographically signs released decision bundles (frozen templates, Drain routing tree, masks, conformance vectors, and flow decisions). `LogstashAgent` verifies signature, sequence and file integrity before the atomic file swap, and Logstash itself runs the conformance vectors before the release goes live (`R9`).
- [x] **SEC-03**: Logstash 9.5+ hot path executes JRuby template matching and decision lookup in one atomically swapped snapshot at 10k–100k rows (match and lookup `<= 10.7 µs/event`, 100% Python-to-JRuby conformance), with `< 1s` reload, zero pipeline restart and `<= 10%` throughput loss on an input-bound pipeline (`H4`). The whole filter's cost, including field-set hashing and conditions, is measured and reported; MA sets its budget. (`translate` was ruled out by spike 004.)

### Universal Fingerprinting & Widening (`FPR`)

- [x] **FPR-01**: Fingerprint key generator produces deterministic `source identity + normalized field-set hash + message template id` keys for both unstructured text logs and empty/structured-body OTel records (closing Spike 001's 15.1M/29.7M structured-record gap without optional-attribute cardinality explosion).
- [x] **FPR-02**: Single-token regex pre-masking (`\b` + `[0-9]` boundary invariant) and Python whitespace-class folding preserve 100% cross-runtime matching parity across frozen Drain3 routing trees and tie-break rules (`H2`).
- [x] **FPR-03**: Explicit template-widening lifecycle (`R10` / `Q3`) detects Drain3 token generalizations, prevents silent semantic drift into destructive or lower-sensitivity flows, and bounds unnecessary re-decision storms (including validated R10 event counting).

### Privacy & Redaction Guardrails (`PRIV`)

- [x] **PRIV-01**: Literal PII sanitizer inspects newly mined Drain3 template strings before bundle compilation so ungeneralized secrets, emails, tokens, or customer identifiers are scrubbed or quarantined before shipping to fleet Logstash nodes (`Q5`).
- [ ] **PRIV-02**: Flow redaction executor enforces `sensitive_where` targeting across structured attributes (`checkout:1`, `email:1`, `payment:1`, `payment:2` per `ADR-06`), message bodies, or both, and applies the configured S3 archive privacy contract (`Q2`: raw recoverable vs. pre-archive redacted).
- [ ] **PRIV-03**: Pre-egress classification scrubber performs deterministic, fail-closed redaction on both sample attribute/body values and literal template tokens before any payload leaves the cluster for EIS (`Q5`).
- [ ] **PRIV-04**: Regionality and entitlement gate enforces explicit operator opt-in for AWS `us-east-1` Cloud Connect EIS egress, verifies commercial endpoint entitlement (`jina-decision-v1`), and falls back cleanly to the deterministic no-model floor when disabled (`ADR-04`).

### Flow Authoring & Deterministic Floor (`FLOW`)

- [x] **FLOW-01**: Flow contract schema defines human-authored data-handling actions (drop, redact, route to ES vs. S3 archive, run processor), natural-language intent description, deterministic precedence order, value conditions, and single-winner vs. multi-flow distributor semantics (`ADR-02`, `ADR-03`, `Q1`).
- [ ] **FLOW-02**: Operators can create, reorder, edit, and version flows with human-written value conditions in `LogstashUI` without writing raw Logstash ruby/grok filter chains (`ADR-03`).
- [ ] **FLOW-03**: Operators can browse discovered fingerprints in `LogstashUI` (with redacted sample attributes/bodies and volume metrics) and manually assign, override, or pin fingerprint-to-flow bindings with zero AI/EIS dependency (`ADR-04`).

### Holding Stream & Governance (`HOLD` / `GOV`)

- [ ] **HOLD-01**: Unknown fingerprints on the Logstash hot path apply source default policy and write to an Elasticsearch holding data stream without blocking outputs, backpressuring `pipeline`-to-`pipeline` queues, or calling external services (`ADR-01`).
- [ ] **HOLD-02**: `LogstashUI` centrally polls and deduplicates held events from Elasticsearch by fingerprint key, mines/updates candidate Drain3 templates, and queues undecided event kinds for human or off-path model assignment.
- [ ] **HOLD-03**: After a signed decision bundle is active across targeted nodes, `LogstashUI` idempotently replays held events to their assigned flow destination (or drops them under approved High-trust rules) and deletes processed holding records using deterministic document IDs.
- [ ] **GOV-01**: Trust-tier state machine auto-promotes Low-trust assignments, enforces shadow-mode telemetry verification before activating Medium-trust mutations (redact, restricted route), and requires explicit human approval (with optional scheduled activation) for High-trust lossy flows (drop, sample, shortened retention).
- [ ] **GOV-02**: Destructive-flow guardrails protect `drop` and `sample` rules against crafted log spoofing via mandatory human value-condition predicates (e.g., severity/attribute bounds) and abnormal frame-length/token-shape checks (`Q7`).

### Evaluation & Off-Path EIS Classification (`EVAL` / `EIS`)

- [ ] **EVAL-01**: Ground-truth benchmark dataset resolves Spike 003's 23/64 `unsure` labels, diagnoses universal misses (`cart:1`, `currency:1`, `kafka:17`), incorporates structured/bodyless OTel event kinds and multi-example attribute rows prior to 14-day retention expiry (`Q4`).
- [ ] **EVAL-02**: Frozen stratified calibration vs. held-out test split and automated scoring harness evaluate flow accuracy, attribute-sensitivity recall (`ADR-06`), and call-to-call consistency without test-set leakage (`Q4`).
- [ ] **EIS-01**: Off-path payload builder packages sanitized template text, normalized field-set schema, and redacted attribute/body samples into token-budgeted classification requests (`ADR-06`).
- [ ] **EIS-02**: Off-path Elastic/EIS inference client executes asynchronous batch/queue classification using non-reasoning, non-pro models (`jina-decision-v1`, `typesafe-jev`, or approved fast tier per `ADR-05`) with rate-limit backoff (600 req/min, 6M tok/min).
- [ ] **EIS-03**: Calibrated decision gate mitigates borderline probability variance (0.33–0.67 swings), meets the adjudicated held-out accuracy and security sensitivity bars, and routes low-confidence or conflicting predictions to human review (`Q4`).
- [ ] **EIS-04**: Semantic sibling grouping clusters structurally fragmented fingerprints from the same source/behavior (e.g., `product-reviews` 89 fingerprints) for bulk flow recommendation and human review in `LogstashUI` (`Q6`).

### Pilot Resilience & Cross-Input Operations (`OPS`)

- [ ] **OPS-01**: New-source onboarding mode batches initial template discovery and holding accumulation during cold-start bursts (e.g., 54 new FPs/hr on OS/MDM logs) before triggering steady-state inference and bundle releases (`H1b`).
- [ ] **OPS-02**: High-variety source detector computes rolling Heaps' law / miss-rate metrics (e.g., `package_script_service` Heaps >= 0.75) and switches non-converging sources to a source-level default flow rather than polluting the dictionary and holding stream (`R8`).
- [ ] **OPS-03**: Adversarial flood controls enforce per-source new-fingerprint quotas, holding-stream write/delete circuit breakers, and EIS inference budget caps so hostile log injection cannot exhaust Elasticsearch I/O or model quotas (`Q7`).
- [ ] **OPS-04**: End-to-end cross-input conformance suite validates uniform fingerprint normalization, flow routing, redaction, and holding replay across both OTLP log receivers and Filebeat/syslog inputs for pilot sign-off (`H5`, `Q8`).

## v2 Requirements

### Signal & Ecosystem Expansion

- **SIG-01**: Extend intent-driven flow classification and hot-path sampling/redaction to OpenTelemetry distributed spans/traces and high-cardinality metric attributes.
- **SIG-02**: Multi-region EIS / sovereign-cloud inference routing once Elastic Inference Service provides EU/non-US regional endpoints and published token pricing.
- **SIG-03**: Automated drift-detection analytics comparing shadow-mode redaction output against downstream SIEM/observability query breakage before promoting Medium-trust rules.
- **SIG-04**: Cross-cluster federation of anonymized, vendor-curated fingerprint packs for common COTS daemons (nginx, systemd, Kubernetes core, Jamf).

## Out of Scope

| Feature | Reason |
|---------|--------|
| Hot-path LLM / HTTP / gRPC inference calls | Violates `ADR-01` and microsecond Logstash throughput budgets |
| Model-generated Logstash filter code or output parameters | Violates `ADR-03`; models map event kinds to human-authored flows only |
| Alerting, paging, incident creation, or anomaly scoring | Violates `ADR-02`; system handles volume data-handling routing/privacy only |
| Local self-hosted LLMs/embeddings inside LogstashUI or Logstash | Violates `ADR-05`; unacceptable memory/GPU footprint for control-plane hosts |
| Live classification via reasoning or pro model tiers | Violates `ADR-05`; latency and cost unsuitable for operational fingerprint queues |
| Automatic activation of `drop` or `sample` flows without human approval | Violates High-trust safety invariant against silent data loss |

## Traceability

| Requirement | Phase | Status |
|-------------|-------|--------|
| SEC-01 | Phase 1 | Complete |
| SEC-02 | Phase 1 | Complete |
| SEC-03 | Phase 1 | Complete |
| FPR-01 | Phase 1 | Complete |
| FPR-02 | Phase 1 | Complete |
| FPR-03 | Phase 1 | Complete |
| PRIV-01 | Phase 1 | Complete |
| FLOW-01 | Phase 1 | Complete |
| FLOW-02 | Phase 2 | Pending |
| FLOW-03 | Phase 2 | Pending |
| PRIV-02 | Phase 2 | Pending |
| HOLD-01 | Phase 2 | Pending |
| HOLD-02 | Phase 2 | Pending |
| HOLD-03 | Phase 2 | Pending |
| GOV-01 | Phase 2 | Pending |
| GOV-02 | Phase 2 | Pending |
| EVAL-01 | Phase 3 | Pending |
| EVAL-02 | Phase 3 | Pending |
| PRIV-03 | Phase 3 | Pending |
| PRIV-04 | Phase 3 | Pending |
| EIS-01 | Phase 4 | Pending |
| EIS-02 | Phase 4 | Pending |
| EIS-03 | Phase 4 | Pending |
| EIS-04 | Phase 4 | Pending |
| OPS-01 | Phase 5 | Pending |
| OPS-02 | Phase 5 | Pending |
| OPS-03 | Phase 5 | Pending |
| OPS-04 | Phase 5 | Pending |

**Coverage:**
- v1 requirements: 28 total
- Mapped to phases: 28
- Unmapped: 0 ✓
