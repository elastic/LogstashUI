# LogstashUI Intent Decision Layer

## What This Is

An intent-driven data-handling control plane and hot-path decision cache for Logstash 9.5+ and LogstashUI v0.5.5+. Operators define named processing **flows** (drop, redact, route to Elasticsearch vs. S3 archive, run processors) accompanied by natural-language intent descriptions, deterministic precedence order, and optional value conditions. Incoming log events are fingerprinted once per event kind (`source identity + field-set hash + message template id`) and matched locally in Logstash at microsecond latency (`translate` lookup + fixed distributor tail) with zero network calls on the event path; unknown fingerprints route safely to an Elasticsearch holding data stream where LogstashUI deduplicates them for human or off-path Elastic Inference Service (EIS) flow assignment, trust-tier gating, signed bundle release via LogstashAgent, and idempotent holding-stream replay.

## Core Value

Decide data-handling once per event kind—never once per event—so microservice and vibe-coded log streams get uniform privacy, retention, and routing enforcement at full Logstash wire speed without brittle hand-written filter sprawl or hot-path model latency, starting from a deterministic no-model floor that works even when inference is offline or restricted.

## Business Context

Hand-written Logstash filter chains break, drift, and leak sensitive payloads at modern microservice velocity because newly emitted log shapes bypass static regex rules silently. Conversely, invoking an LLM or remote classifier per log event is orders of magnitude too slow and expensive for high-volume observability and security pipelines (100k+ eps). By separating **flow mechanics** (human-authored actions, destinations, precedence, and trust gates in LogstashUI) from **event-kind classification** (matching frozen Drain3/structural fingerprints locally in JRuby while classifying novel fingerprints off-path), organizations gain deterministic throughput, auditable change control, and graceful degradation across regulated, air-gapped, or cost-constrained environments.

## Requirements

### Validated

- ✓ **LogstashUI v0.5.5 Django 6.0 control plane & fleet management** — existing host codebase (`Management`, `PipelineManager`, `Monitoring`, `AI`, `API`, `LogstashAgent` relay).
- ✓ **H1 text-body fingerprint convergence (Spike 001)** — real-order 14-day replay on OTel demo text records (14.65M events -> 446 fingerprints, 99.999% cache hit rate with regex pre-masking) and lab syslog (723.7k events -> 82 fingerprints), plus empirical characterization of MDM/OS onboarding bursts and high-variety script relays.
- ✓ **H2 hot-path template matching throughput & conformance (Spike 002)** — Logstash 9.5.2 JRuby matcher measured at ~8.0–10.7 µs/event worker cost (zero measurable throughput loss at 8 workers input-bound, 168k–188k eps) and 100% conformance across 204k lines when shipping frozen templates, Drain3 routing tree, tie-break rules, single-token `\b`+`[0-9]` masks, and Python whitespace-class folding.
- ✓ **H3 initial model agreement baseline & attribute necessity (Spike 003)** — verified that attribute context (`checkout:1`, `email:1`, `payment:1`, `payment:2`) is mandatory for sensitive-data detection and benchmarked EIS `jina-decision-v1`, `typesafe-jev`, Flash, and frontier models against 64 OTel fingerprints.

### Active

- [ ] **Verified security & release mechanics (`R9`, `H4`)** — cryptographic bundle signing in LogstashUI, signature/path verification in LogstashAgent (including live verification of port 9500 auth/traversal fixes), and standalone `translate` dictionary + matcher artifact hot-reload at 10k–100k rows without full pipeline restarts or >1s stalls.
- [ ] **Universal event fingerprinting & template privacy** — deterministic key construction covering both unstructured text logs and the 50.8% empty/structured-body OTel records (`source identity + field-set hash + template id`), explicit template-widening policy (`R10`), literal PII sanitization before templates enter fleet release bundles, and `sensitive_where` attribute vs. body redaction wiring.
- [ ] **Deterministic no-model floor & holding-stream lifecycle** — LogstashUI flow authoring, human-ordered precedence, value conditions, manual fingerprint-to-flow assignment, trust-tier enforcement (Low auto, Medium shadow-first, High human-approved), central holding-stream pull/deduplication, and idempotent deterministic-ID move/delete replay.
- [ ] **Calibrated off-path EIS classification** — adjudicated ground-truth + held-out evaluation split, fail-closed pre-egress sample & template redaction for AWS `us-east-1` EIS constraints, attribute-enriched classification payloads, and calibrated model/hybrid gate meeting accuracy and security bars.
- [ ] **Operational & adversarial resilience** — new-source batch onboarding (`H1b`), high-variety source fallback policy (`R8` Heaps' exponent detection), semantic sibling grouping (`Q6`), adversarial template spoofing/flooding defenses (`Q7`), and cross-input OTLP + Filebeat parity (`H5`).

### Out of Scope

- **Hot-path network or model calls** — nothing on the Logstash event path may call EIS, LogstashUI, or external services, nor introduce blocking `pipeline` outputs on cache misses.
- **Model-authored actions, destinations, or filter parameters** — models only map fingerprints to human-defined flows (and optionally flag `sensitive_where` category); humans own all actions, value conditions, and precedence.
- **Actionable / incident-response decisions** — paging, alerting, anomaly scoring, or SOAR triggers are excluded (ADR-02 restricts scope strictly to data-handling decisions at volume).
- **Local / self-hosted inference models and reasoning/pro tiers on live loops** — excluded by ADR-05 due to latency, footprint, and unit cost.
- **Unapproved destructive actions** — drop, sampling, and retention-shortening flows never auto-activate without explicit High-trust human approval.
- **Distributed traces and metrics signals in v1** — v1 targets log records only (OTLP logs, Beats, syslog).

## Context

An independent audit of the ingested design snapshot (`r3.15`) and Spikes `001`–`003` surfaced critical blind spots and unverified assumptions that earlier drafts under-weighted. Roadmap execution and phase discussions must confront these directly:

1. **50.8% Blind Spot on Structured / Empty-Body OTel Logs (Spike 001 Gap)**: Spike 001 replayed 14.65M text-bearing records out of 29.7M total OTel demo logs—skipping **15.1M records** with empty or structured bodies and omitting `source identity + field-set hash` from replay keys. In OTel-native estates, structured attributes carry the event semantics (and sensitive fields per ADR-06). Fingerprinting must treat structured/bodyless events as first-class keys without triggering combinatorial field-set cardinality explosions when optional attributes jitter.
2. **Unverified `translate` Scale & Standalone Delivery (`H4`)**: No empirical run has tested Logstash's `translate` filter at 10k–100k fingerprint rows for reload latency (<1s target), memory footprint, structured `[@metadata][decision]` payload parsing, or LogstashAgent delivering updated dictionary/tree files **without** forcing a disruptive full Logstash pipeline reload.
3. **Live Relay Security Boundary (`R9`)**: LogstashAgent distributes decision artifacts across the fleet over port 9500. Beyond adding bundle signing, `LogstashAgent#11` and `LogstashUI#218` (authentication and path-traversal fixes) require live adversarial verification before LogstashAgent is trusted to write dictionary and matcher artifacts onto Logstash nodes.
4. **Template Widening (`R10`): Semantic Drift vs. Re-Decision Storms**: In Spike 001, post-warmup OTel template generalizations outnumbered brand-new fingerprints (46 vs. 34), and lab syslog `mgd` hit 24 generalizations/hr (failing H1 if every widening triggers re-decision). Yet silently keeping an old flow decision when Drain3 widens a token to `<*>` risks **semantic drift** (e.g., a harmless narrow template widening until it swallows sensitive or high-severity lines into a `drop` flow). Additionally, the R10 counting fix in Spike 001 remains unreviewed.
5. **Literal PII Baked into Shipped Templates & US-Only EIS Egress (`Q5`)**: Regex pre-masking catches common IDs/IPs, but novel free-text PII (names, secrets, URLs with tokens, customer strings) that appears before Drain3 generalizes a slot gets **baked literally into the mined template text**. Under the current architecture, frozen templates ship to *every* Logstash node in release bundles and egress to EIS (`us-east-1` only, undocumented EU residency/pricing, `jina-decision-v1` CC BY-NC 4.0 weights constraint). Template-level PII scrubbing and residency fail-closed gates are mandatory, not just sample-event redaction.
6. **H3 Evaluation Fragility (`0.881` vs `0.90` Bar)**: Spike 003's 64-row OTel benchmark has **23/64 `unsure` draft labels** authored by one person, **zero held-out test split** (prompts/models were compared on the full 64 rows), **13/64 rows with only 1 unique log example**, **3 universal misses** across every model tested (`cart:1`, `currency:1`, `kafka:17`), and a 14-day ES retention cutoff preventing identical re-fetches. Furthermore, `jina-decision-v1` exhibits 0.33–0.67 probability swings across identical calls on borderline items, while frontier reasoning models scored *lower* (81–83%) than Flash/GPT-6.2-sol (87.8–88.1%)—indicating rubric/label ambiguity rather than raw model capability deficit.
7. **Holding-Stream Write/Delete Amplification & Replay Idempotency**: Cache misses write to an ES holding data stream and are later read by LogstashUI, re-indexed to target destinations, and deleted by deterministic document ID. Under onboarding bursts (`install.log` 54 FPs/hr) or permanent 0.5–2% miss tails (`package_script_service` Heaps 0.75), ES delete-by-query / tombstone merge overhead and partial-failure replay loops could degrade cluster health unless bounded by circuit breakers, TTLs, and `R8` source bypasses.
8. **Sibling Template Explosion (`Q6`) & Adversarial Log Input (`Q7`)**: Services like `product-reviews` produced 89 distinct fingerprints for one semantic behavior. Meanwhile, untrusted user inputs echoed into logs can either **spoof** an approved `drop` template (hiding attacker activity) or **flood** unique token shapes to exhaust holding storage and EIS inference quotas (600 req/min on `jina-decision-v1`).

## Constraints

- **Hot-Path Latency & Isolation**: Zero network I/O on the Logstash hot path; <= 10–11 µs/event added worker CPU cost (<= 10% throughput impact on realistic >= 75 µs pipelines); zero blocking `pipeline`-to-`pipeline` miss outputs.
- **Matcher Conformance Invariant**: 100% parity between Python Drain3 authoring in LogstashUI and JRuby hot-path matching in Logstash 9.5+, enforced by shipping a held-out conformance test vector in every signed release bundle and preserving single-token `\b` + `[0-9]` mask boundaries plus Python whitespace folding.
- **Runtime Stack Compatibility**: Host control plane is Python >= 3.12 / Django 6.0 (LogstashUI v0.5.5); data plane is Logstash 9.5+ (JRuby/Java) + Elastic Stack 9.6+; offline/air-gapped packaging (`packaging/offline`) must remain functional for the deterministic no-model floor.
- **EIS Operational & Legal Guardrails**: Off-path inference restricted to non-reasoning/non-pro tiers (ADR-05); pre-egress deterministic PII redaction must fail closed; respect `us-east-1` regionality (opt-in/disabled when residency forbids US egress) and verify commercial license entitlement on Elastic managed endpoints (`jina-decision-v1` upstream weights are CC BY-NC 4.0).
- **Trust-Tier Safety Floor**: Destructive or lossy flows (`drop`, `sample`, shortened retention) require High-trust human sign-off; `redact` and restricted-route flows default to Medium-trust shadow verification before live mutation.

## Key Decisions

| ID | Decision | Rationale | Status |
|----|----------|-----------|--------|
| ADR-01 | LogstashUI handles deterministic control plane; Elastic agent runs off-path EIS inference; LogstashAgent relays signed bundles; zero hot-path callouts | Preserves Logstash throughput and isolates pipeline stability from control-plane/LLM outages | Locked |
| ADR-02 | Scope restricted to high-volume data-handling decisions (drop, redact, ES vs. S3, run processor), excluding actionable/alerting decisions | Data-handling tolerates eventual convergence via holding stream and maps cleanly to static per-kind cache lookups | Locked |
| ADR-03 | Humans define flows, descriptions, precedence order, and value conditions; models only assign event fingerprints to flows | Eliminates hallucinated filter syntax/actions and guarantees deterministic overlap resolution | Locked |
| ADR-04 | Exploratory boundary-finding engineering with a mandatory deterministic no-model floor (cache + manual LogstashUI assignment) | Delivers standalone value in air-gapped/regulated deployments and decouples core plumbing from LLM accuracy ceilings | Locked |
| ADR-05 | Exclude reasoning/pro model tiers on live classification loops and exclude local self-hosted models | Reasoning/pro tiers violate latency/cost budgets; local models bloat LogstashUI operational footprint | Locked |
| ADR-06 | `checkout:1`, `email:1`, `payment:1`, and `payment:2` are ground-truth sensitive via structured attributes | Confirmed by Spike 003 payload inspection; proves body-only classification leaks regulated fields | Locked |
| ADR-07 | Decide once per event kind via decision model + hot cache across all inputs | Replaces fragile per-service regex maintenance and unaffordable per-event LLM inference | Locked |
| ADR-08 | Authoritative evidence is Spike 001 (real-order), Spike 002 (Logstash 9.5.2 benchmark/conformance), and Spike 003; 12-18 simulated runs are reference-only | Earlier simulated runs (`58e8be0`, `0657ea8`) lacked real event ordering and JRuby runtime fidelity | Locked |

<decisions>
  <locked>
    - ADR-01: Control/inference/relay split with zero hot-path external calls.
    - ADR-02: High-volume data-handling routing/redaction/retention scope only (no alerting/actionable decisions).
    - ADR-03: Human-authored flows, descriptions, order, and value conditions; model assigns fingerprints to flows only.
    - ADR-04: Boundary-finding progression anchored on a working deterministic no-model floor.
    - ADR-05: No reasoning/pro model tiers (except offline batch experiments) and no local models.
    - ADR-06: Attribute-held sensitivity ground truth (`checkout:1`, `email:1`, `payment:1`, `payment:2`).
    - ADR-07: Once-per-event-kind decision caching architecture.
    - ADR-08: Spikes 001, 002, and 003 supersede 2026-12-18 simulated spike runs.
  </locked>
  <open_for_discuss_phase>
    - Q1 (Phase 1): Single winning flow per event fingerprint (resolved by human precedence) vs. multi-flow fan-out (`clone`/multi-route distributor semantics).
    - Q2 (Phase 1 / Phase 2): S3 archive payload policy — raw archival (making erroneous drops recoverable) vs. pre-archive redaction (keeping sensitive data in a single governed store).
    - Q3 / R10 (Phase 1 / Phase 2): Template generalization policy — re-decide on every widening, gate re-decision on token-erosion/risk heuristics, or freeze flow binding unless a High-trust/drop flow is affected; plus review of Spike 001 R10 counting fix.
    - Q4 (Phase 4): Closing or recalibrating the H3 0.881 vs. 0.90 gap — adjudicating the 23/64 `unsure` labels, establishing a frozen held-out evaluation split before 14-day retention expiry, resolving `cart:1`/`currency:1`/`kafka:17`, and stabilizing borderline model variance.
    - Q5 (Phase 1 / Phase 3): End-to-end sensitive data containment — wiring `sensitive_where` (attribute vs. message body redaction) and preventing literal PII in ungeneralized Drain3 templates from shipping to fleet nodes or egressing to `us-east-1` EIS.
    - Q6 (Phase 4 / Phase 5): Semantic sibling template consolidation (e.g., `product-reviews` 89 fingerprints) — central grouping/clustering in LogstashUI vs. accepting flat decision volume.
    - Q7 (Phase 2 / Phase 5): Adversarial log resilience — preventing crafted inputs from spoofing a `drop` template (e.g., value-condition guards / length & entropy bounds) or flooding holding streams and EIS rate limits.
    - Q8 (All Phases / Phase 5): Pilot readiness gate — minimum viable verification bar for first customer pilot (H4/R9/structured OTel/no-model floor) vs. deferred scale & OS/MDM enhancements.
  </open_for_discuss_phase>
</decisions>
