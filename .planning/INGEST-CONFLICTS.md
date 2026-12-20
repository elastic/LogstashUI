## Conflict Detection Report

### BLOCKERS (0)

None.

### WARNINGS (0)

None.

### INFO (3)

[INFO] Auto-resolved: ADR (precedence 0) > SPEC (precedence 1) on flows vs per-intent arbitrary questions
  Found: source: .planning/ingest/design-snapshot-2026-12-19.md (§1, §4.2, §6, §9 Q1) originally framed rules around arbitrary per-intent predicate/choice questions (including actionable failure intents) with conservative action-tier tie-breaking, before recording the shift to flows in review log §12 r3.5.
  Note: source: .planning/HANDOFF-gsd-intent-decision-layer-2026-12-19.md (ADR-02, ADR-03, precedence 0) locks scope to data-handling flows at volume (drop, redact, Elasticsearch vs S3, run a processor — excluding actionable decisions) where people define flows, flow precedence order, and value conditions, and the model assigns fingerprints to flows. ADR wins; synthesized intel in constraints.md and decisions.md enforces the flow-based model.

[INFO] Auto-resolved: ADR (precedence 0) > SPEC (precedence 1) on decision model input payload and candidate model scope
  Found: source: .planning/ingest/design-snapshot-2026-12-19.md (§2, §4.0, §4.1) initially specified EIS decision models (`_inference/decision`) classifying redacted message samples, before review log §12 r3.10–r3.12 evaluated chat models and attribute-enriched inputs.
  Note: source: .planning/HANDOFF-gsd-intent-decision-layer-2026-12-19.md (ADR-04, ADR-05, ADR-06, precedence 0) and source: .planning/spikes/003-decision-model-agreement/README.md establish that model input must include record attributes alongside message body, lock sensitive labels for `checkout:1`, `email:1`, `payment:1`, and `payment:2`, exclude reasoning/pro tiers and local models, and establish a no-model manual flow-assignment floor in LogstashUI. ADR wins in synthesized intel.

[INFO] Auto-resolved: ADR (precedence 0) > DOC on invalidated synthetic spike verdicts in Spike 001 and Spike 002
  Found: source: .planning/spikes/001-fingerprint-cardinality/README.md (§ Results) and source: .planning/spikes/002-template-matching-throughput/README.md (§ Results) retain historical `VALIDATED` sections from initial simulated/Python runs alongside later `Review` sections downgrading them to `INCONCLUSIVE` / `VALIDATED-WITH-CONDITIONS`.
  Note: source: .planning/HANDOFF-gsd-intent-decision-layer-2026-12-19.md (ADR-08, precedence 0) locks that earlier simulated `/gsd:spike H1+H2` outputs (`simulate.py`, `server.py`, `benchmark.py`, `CONVENTIONS.md`) are reference-only and excluded as planning evidence in favor of real-order replay (001), Logstash 9.5.2 benchmark/conformance (002), and attribute-enriched model scoring (003). ADR wins in synthesized intel.
