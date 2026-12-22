# Synthesized Architectural Decisions

## ADR-01: Component topology and no network call on the event path
- source: .planning/HANDOFF-gsd-intent-decision-layer-2026-12-19.md
- status: locked
- decision: Built as a Logstash/LogstashUI feature. LogstashUI performs the deterministic work, an agent on Elastic performs EIS inference, and LogstashAgent relays the released set to Logstash nodes. Nothing on the event path calls out over the network.
- scope: intent decision layer, LogstashUI, Logstash, LogstashAgent, EIS inference, Elasticsearch

## ADR-02: Scope narrowed to data-handling decisions at volume (not actionable decisions)
- source: .planning/HANDOFF-gsd-intent-decision-layer-2026-12-19.md
- status: locked
- decision: Scope is strictly data-handling decisions at volume (observability and security routing): drop, redact, Elasticsearch vs S3 routing, run a processor. Actionable/incident decisions are excluded.
- scope: intent decision layer, flows, Logstash, Elasticsearch, S3 archive

## ADR-03: Person-defined flows, model fingerprint-to-flow assignment, and deterministic precedence
- source: .planning/HANDOFF-gsd-intent-decision-layer-2026-12-19.md
- status: locked
- decision: A person defines flows (processing paths), each with a description of the data it is for. The model assigns each kind of event (fingerprint) to a flow. A person-written flow order resolves overlaps. Value conditions are person-written; the model never writes actions or parameters.
- scope: flows, fingerprint cache, LogstashUI, EIS inference

## ADR-04: Exploratory boundary-finding framing and no-model floor
- source: .planning/HANDOFF-gsd-intent-decision-layer-2026-12-19.md
- status: locked
- decision: The work is exploratory to find where the boundary holds across layers rather than a single pass/fail gate. A no-model floor exists: fingerprint cache plus flows assigned manually by a person in LogstashUI.
- scope: intent decision layer, LogstashUI, fingerprint cache, flows

## ADR-05: Model candidate exclusions (no reasoning/pro tiers, no local models)
- source: .planning/HANDOFF-gsd-intent-decision-layer-2026-12-19.md
- status: locked
- decision: Reasoning and pro model tiers are excluded as candidates (too slow and costly unless batch-only). Local models are excluded.
- scope: EIS inference, intent decision layer

## ADR-06: Ground-truth sensitive-data labels for attribute-held OTel fingerprints
- source: .planning/HANDOFF-gsd-intent-decision-layer-2026-12-19.md
- status: locked
- decision: Fingerprints `checkout:1`, `email:1`, `payment:1`, and `payment:2` are classified as sensitive (attribute-held personal/payment data).
- scope: intent decision layer, EIS inference, fingerprint cache

## ADR-07: Core caching rationale — decide once per kind of event
- source: .planning/HANDOFF-gsd-intent-decision-layer-2026-12-19.md
- status: locked
- decision: Hand-written per-input filters do not scale across microservices and varied producers, while per-event model inference is too slow and costly for monitoring and security volume. A decision model paired with a fingerprint cache decides once per kind of event using uniform flow criteria across inputs.
- scope: intent decision layer, fingerprint cache, flows, Logstash

## ADR-08: Disregard earlier flash-based synthetic spike verdicts
- source: .planning/HANDOFF-gsd-intent-decision-layer-2026-12-19.md
- status: locked
- decision: Earlier `/gsd:spike H1+H2` simulated verdicts (`58e8be0`, `0657ea8`) and `.planning/spikes/CONVENTIONS.md` / `simulate.py` / `server.py` / `benchmark.py` are reference only and not planning inputs; authoritative evidence is the real-order replay (001), the Logstash 9.5.2 measurement (002), and spike 003.
- scope: intent decision layer, drain3 routing tree, fingerprint cache
