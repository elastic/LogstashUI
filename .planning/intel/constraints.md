# Synthesized Technical Constraints

## Non-blocking hot path and zero new blocking outputs
- source: .planning/ingest/design-snapshot-2026-12-19.md
- type: nfr
- content: Logstash nodes make zero network calls per event on the hot path and introduce no new blocking output on the miss path (`pipeline` output `ensure_delivery => false` and full persistent queues block upstream traffic). Cache misses take the source's default policy and route to an existing holding destination (e.g., a `holding` data stream in Elasticsearch) from which LogstashUI pulls and deduplicates centrally.

## Hot-path template matching worker-cost budget
- source: .planning/ingest/design-snapshot-2026-12-19.md
- type: nfr
- content: Measured inside Logstash 9.5.2, JRuby whitespace-fold + regex pre-masking + Drain3 routing-tree lookup + `translate` lookup costs ~8.0–8.5 µs per event at 1 worker and 10.5–10.7 µs at 8 workers (zero measurable throughput loss on input-bound pipelines at 168k–188k eps across 8 workers; -32.9% on single-worker CPU-saturated baseline). Throughput loss remains <= 10% when existing pipeline worker cost T >= ~75 µs (1 worker) or ~95 µs (8 workers). Use `\b` with `[0-9]` ASCII-compatible masks (Joni `\b` is Unicode-aware) or a Java filter to minimize hot-path cost.

## EIS decision model rate limits, region, and pre-egress sample redaction
- source: .planning/ingest/design-snapshot-2026-12-19.md
- type: nfr
- content: EIS `jina-decision-v1` enforces 600 requests/min and 6M input tokens/min per organization (max 864,000 requests/day) and is hosted in AWS `us-east-1` only (reached via Cloud Connect for self-managed clusters). Samples sent to EIS must undergo deterministic pre-egress redaction (pattern masking or field drops; fail-closed by sending nothing on redaction error). Self-hostable `jina-decision-v1` weights are licensed CC BY-NC 4.0 (non-commercial).

## Fingerprint cache key and single-token mask matching invariant
- source: .planning/ingest/design-snapshot-2026-12-19.md
- type: schema
- content: Event fingerprint key is `source identity + field-set hash + message template id`. Intent/flow versions are stored on rule answers rather than in the cache key to avoid fleet-wide cold starts on edits. Node-side template matchers must treat each mask as a single token and enforce exact token/mask boundaries so records from other templates are never cross-matched under the wrong key.

## Rule record schema, fixed flow questions, and decision input attributes
- source: .planning/ingest/design-snapshot-2026-12-19.md
- type: schema
- content: Per-fingerprint rule records store `{fingerprint, flow answers/probabilities with version, derived actions, risk tier, model id, decided_at, ttl, status}`. Per ADR-02 and ADR-03 (and SPEC §12 r3.5, r3.12), model questions are fixed around person-defined data-handling flows and sensitive-data presence/field naming; model input must include record attributes, severity, scope, and event name in addition to message body; deterministic code derives actions using person-written flow order and person-written value conditions. Answers below confidence threshold evaluate to `UNKNOWN` (default policy).

## Signed release bundle contract and conformance gate
- source: .planning/ingest/design-snapshot-2026-12-19.md
- type: protocol
- content: Releases distributed from LogstashUI via Elasticsearch rule store and LogstashAgent are a security boundary: LogstashUI cryptographically signs every release and LogstashAgent verifies the signature before writing local files. Precondition R9 requires live verification of LogstashAgent port 9500 API auth and path-traversal fixes (`LogstashAgent#11`, `LogstashUI#218`) before shipping. Every release bundle must carry the frozen template set, Drain3 routing tree, tie-break rule, variable masking rules, Python/Ruby whitespace class, and a held-out conformance test suite (including synthetic misses and non-breaking spaces). Consistency across nodes is eventual per poll interval; High-tier releases activate at a scheduled timestamp.

## Enforcement interface via `translate` metadata and fixed action tail
- source: .planning/ingest/design-snapshot-2026-12-19.md
- type: api-contract
- content: Local Logstash enforcement uses `translate` (file reload on `refresh_interval`) to map fingerprints to `@metadata` decision fields (`[@metadata][decision][route]`, `[tags]`, `[sample_rate]`, `[tier]`, `[shadow]`), followed by a fixed action tail / downstream per-flow pipeline distributor written once for a closed action vocabulary. Shadow mode sets `[@metadata][decision][shadow]` to log prospective actions without executing them. Practical `translate` dictionary scaling (10k–100k rows), reload stalls (< 1 s), structured target encoding, and LogstashAgent standalone dictionary file delivery vs inlined config reload remain unverified (targeted by H4).

## Action trust tiers, conservative conflict resolution, and idempotent replay
- source: .planning/ingest/design-snapshot-2026-12-19.md
- type: protocol
- content: Actions follow three trust tiers: Low (tag, enrich, non-destructive route — applied automatically), Medium (route to restricted index, redact — shadow mode first, then promoted), and High (drop, sample, shorten retention — never automatic; requires human approval in LogstashUI). Conflicting matches resolve conservatively (`keep > sample > drop`). Once a fingerprint rule is released, held events in the holding destination are moved (re-routed and deleted, not copied) using deterministic document IDs for idempotency. High-variety relay sources whose template growth does not plateau after N days (R8) must be detected and assigned a source-level policy rather than per-template decisions; new-source onboarding bursts (H1b) are handled as batch onboarding decisions.

## EIS decision inference API contract
- source: .planning/ingest/design-snapshot-2026-12-19.md
- type: api-contract
- content: Off-path Elastic inference agent calls `POST /_inference/decision/{endpoint_id}` (e.g., `.jina-decision-v1_decision`, `.typesafe-jev-1.13_decision`, `.typesafe-jev-1.14_decision`) with one input per request and multiple named questions under `task_settings.questions`, supporting `predicate` (returns probability), `choice` (1–255 options map, returns choice, confidence, probabilities), and `score` (2–10 levels). Decision models return probabilities only (no free text or rationales), so field-location questions (`sensitive_where`) must supply candidate field/attribute names as `choice` options.

## Explicit v1 non-goals
- source: .planning/ingest/design-snapshot-2026-12-19.md
- type: protocol
- content: Excluded in v1: per-event model calls on the hot path; model-authored actions, destinations, or parameters; applying drop or sample without human approval; distributed traces (v1 targets logs only).
