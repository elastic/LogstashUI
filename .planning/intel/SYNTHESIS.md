# Document Ingestion Synthesis Summary

## Document Counts by Type
- **Total classified documents synthesized:** 6
  - **ADR:** 1 (`.planning/HANDOFF-gsd-intent-decision-layer-2026-12-19.md`, precedence `0`)
  - **SPEC:** 1 (`.planning/ingest/design-snapshot-2026-12-19.md`, precedence `1`)
  - **PRD:** 0
  - **DOC:** 4
    - `.planning/ingest/eis-decision-models-snapshot-2026-12-19.md`
    - `.planning/spikes/001-fingerprint-cardinality/README.md`
    - `.planning/spikes/002-template-matching-throughput/README.md`
    - `.planning/spikes/003-decision-model-agreement/README.md`
- **Cross-reference cycle detection:** Passed (0 cycles detected across ingested graph; max depth 2 <= 50 cap).

## Decisions Locked
- **Count:** 8 locked architectural decisions (`ADR-01` through `ADR-08`)
- **Source:** `.planning/HANDOFF-gsd-intent-decision-layer-2026-12-19.md` (`## Decided (MA). Take these as given` & `## Earlier GSD output is not an input`)
- **Summary of locked baseline:**
  - `ADR-01`: Logstash/LogstashUI feature topology (LogstashUI deterministic control plane, Elastic agent for EIS inference, LogstashAgent relay, zero network calls on the Logstash hot path).
  - `ADR-02`: Data-handling decisions at volume only (drop, redact, ES vs S3, run processor); no actionable alerting decisions.
  - `ADR-03`: Person-defined flows with descriptions, person-written overlap precedence order, and person-written value conditions; model only assigns fingerprints to flows and never authors actions/parameters.
  - `ADR-04`: Exploratory boundary-finding framing backed by a deterministic no-model floor (fingerprint cache + manual flow assignment in LogstashUI).
  - `ADR-05`: Reasoning/pro model tiers and local models excluded.
  - `ADR-06`: `checkout:1`, `email:1`, `payment:1`, and `payment:2` locked as ground-truth sensitive (attribute-held).
  - `ADR-07`: Cache-per-event-kind rationale (scales with templates rather than event volume, uniform criteria across inputs).
  - `ADR-08`: Earlier simulated spike runs (`58e8be0`, `0657ea8`) are reference-only; real-order replay (001), Logstash 9.5.2 measurements (002), and spike 003 are the authoritative evidence.

## Requirements Extracted
- **Count:** 0 explicit PRD requirements (no `PRD` documents in manifest; downstream `gsd-roadmapper` derives `REQUIREMENTS.md` from `decisions.md`, `constraints.md`, and open questions in `context.md`).

## Constraints Extracted
- **Count:** 10 technical constraints from `.planning/ingest/design-snapshot-2026-12-19.md`
- **Breakdown by type:**
  - `nfr` (3): Non-blocking hot path & zero new blocking outputs (pull-from-holding miss handling); Logstash 9.5.2 hot-path worker-cost budget (~8.5 µs 1-worker / ~10.7 µs 8-worker); EIS rate limits (600 req/min), US-only region (`us-east-1`), CC BY-NC weights, and mandatory pre-egress deterministic sample redaction.
  - `schema` (2): Fingerprint cache key (`source identity + field-set hash + message template id`, version-free key, single-token mask matching invariant); Rule record schema & mandatory record-attribute inclusion in model decision inputs.
  - `protocol` (3): Signed release bundle security boundary (R9 `LogstashAgent#11` / `LogstashUI#218` live auth verification precondition + Drain3 routing tree, tie-break, masks, whitespace class, and held-out conformance suite); Action trust tiers (Low auto, Medium shadow-first, High human-approved), R8 high-variety source fallback, H1b onboarding batching, and idempotent move-from-holding replay; Explicit v1 non-goals (logs only, no per-event calls, no unapproved drops/sampling).
  - `api-contract` (2): Local `translate` `@metadata` decision fields + fixed action tail / flow pipeline distributor (H4 targets 10k–100k reload & standalone dictionary delivery); EIS `POST /_inference/decision/{id}` predicate/choice/score payload contract.

## Context Topics
- **Count:** 5 consolidated topics in `context.md`
  1. EIS Decision Models Availability, Licensing, and Probed API Behavior
  2. Spike 001 Evidence — Fingerprint Cardinality, Masking, Onboarding Bursts, and R10 Generalizations (H1)
  3. Spike 002 Evidence — Frozen Template Matching Throughput and Cross-Language Conformance in Logstash (H2)
  4. Spike 003 Evidence — Decision and Chat Model Agreement with Record Attributes (H3 — no model clears 0.90 strict flows; GPT-6.2 sol at 0.881 and Gemini 3.8 Flash at 0.878 closest at 3/5 bars)
  5. Open Planning Questions Requiring Downstream Resolution (8 open questions Q1–Q8 from `HANDOFF-gsd-intent-decision-layer-2026-12-19.md`, plus unrun H4/H5 and pilot phasing)

## Conflicts Summary
- **Blockers:** 0
- **Competing variants (Warnings):** 0
- **Auto-resolved (Info):** 3 (ADR precedence `0` overriding earlier SPEC r1–r3 prose on flows vs intents, attribute-enriched model input & candidate exclusions, and invalidation of earlier synthetic spike verdicts)
- **Detailed report:** `/Users/michaelalbert/Documents/Claude/Projects/LogstashUI-otel/.planning/INGEST-CONFLICTS.md`

## Synthesized Intel Files
- Decisions: `/Users/michaelalbert/Documents/Claude/Projects/LogstashUI-otel/.planning/intel/decisions.md`
- Requirements: `/Users/michaelalbert/Documents/Claude/Projects/LogstashUI-otel/.planning/intel/requirements.md`
- Constraints: `/Users/michaelalbert/Documents/Claude/Projects/LogstashUI-otel/.planning/intel/constraints.md`
- Context: `/Users/michaelalbert/Documents/Claude/Projects/LogstashUI-otel/.planning/intel/context.md`
