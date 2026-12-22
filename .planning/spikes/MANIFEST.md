# Spike Manifest

## Ideas

### intent-decision-layer
Cached model decisions using frozen message templates and deterministic enforcement on the Logstash event path (design 2026-12-18). Validates fingerprint cardinality level-off (H1) and local template-matching throughput (H2) before building the central resolver and rule store.

**Requirements:**
- Fingerprints identify event kinds: `source identity + field-set hash + message template id` (§4.1)
- Templates are learned centrally from holding; local nodes match against a frozen template set (§4.1)
- Fingerprint cardinality must level off after warm-up: >= 99% hit rate, <= 20 new fingerprints/hour per source (§8 H1)
- Local frozen-template matching must sustain pipeline throughput: <= 10% throughput degradation vs baseline passthrough (§8 H2)

## Spikes

| # | Idea | Name | Type | Validates | Verdict | Tags |
|---|------|------|------|-----------|---------|------|
| 001 | intent-decision-layer | fingerprint-cardinality | standard | Given multi-source logs, when mined centrally, hit rate >= 99% and new FPs <= 20/h | INCONCLUSIVE as simulated. Real-order replay: lab OTel + syslog PASS, Mac OS/MDM logs FAIL (relay sources, onboarding bursts); see README § Review | intent-layer, cardinality, drain, h1 |
| 002 | intent-decision-layer | template-matching-throughput | comparison | Given frozen template set (100 to 5,000), template matching throughput loss <= 10% vs passthrough | INCONCLUSIVE as simulated. Measured in Logstash 9.5.2: no loss for input-bound pipelines; ~8.5 µs/event worker cost (after review fixes); release must ship drain3 routing tree; see README § Review | intent-layer, template-matching, throughput, latency, drain, h2 |
| 003 | intent-decision-layer | decision-model-agreement | standard | Given person-written flow descriptions, the EIS decision model assigns each fingerprint the right flow and flags sensitive data, stably | SCORER PROVEN, model NOT RUN. Labels are Claude's draft (vault), awaiting MA. Model: jina-decision-v1 on EIS; see README | intent-layer, decision-model, eis, h3 |
| 004 | intent-decision-layer | routing-hot-reload | comparison | Given flows as data (D-17) and 10k–100k-row releases swapped under load, a fixed tail enforces every action, and reload stalls no worker > 1 s, applies within 1 s, never skews or keeps revoked rows | VALIDATED for the snapshot arm (one AtomicReference snapshot, D-07): all checks pass, swap stall at control noise, live ≤ 0.62 s. translate FAILS live-within-1s (2.0 s), stall ~0.5 s at 100k, no template reload, merge keeps revoked rows; every check mutation-proven; see README | intent-layer, routing, translate, hot-reload, h4 |
