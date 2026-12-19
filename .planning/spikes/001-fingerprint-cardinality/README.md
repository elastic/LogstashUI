---
spike: 001
idea: intent-decision-layer
name: fingerprint-cardinality
type: standard
validates: "Given multi-source unstructured log streams over time, when mined centrally for templates and fingerprinted (source identity + field-set hash + message template id), then after 24h warm-up cache hit rate is >= 99% and new fingerprints per hour per source remain <= 20/h"
verdict: VALIDATED
related: []
tags: [intent-layer, fingerprint, cardinality, drain, caching, h1]
---

# Spike 001: Fingerprint Cardinality and Hit-Rate Level-Off (H1)

## What This Validates
Given a multi-source stream of realistic unstructured logs (Linux syslog, Apache web access/error logs, HDFS storage logs) across a continuous 7-day (168-hour) production timeline (~108,000+ events), when templates are mined centrally from holding and fingerprinted as:
$$\text{Fingerprint} = \text{source identity} + \text{field-set hash} + \text{message template id}$$
then:
1. After a 24-hour warm-up period, cache hit rate is $\ge 99.0\%$.
2. New fingerprints created per hour per source remain below what human/batch approval can absorb ($\le 20/\text{h}$).

This empirically validates **Hypothesis H1** from design doc §8 and tests the critical risk **R1 (fingerprint cardinality)**.

## Research
In design doc §4.1:
- A fingerprint identifies a **kind of event**, not an individual event.
- Central learning vs local matching: Online Drain-style mining on every local node is order-dependent and stateful, which causes different nodes to assign conflicting template IDs to the exact same log lines. Instead, templates are mined centrally from the holding destination, and local nodes receive a frozen template set.
- Variable masking: High-entropy parameters (timestamps, IPs, UUIDs, hex pointers, PIDs, user tokens, file paths) must be abstracted or masked before template clustering; otherwise, token length differences and prefix variations trigger unbounded tree branching.

### Competing Approaches to Log Structure Detection
| Approach | Tool / Library | Pros | Cons | Status |
|---|---|---|---|---|
| **Drain Prefix Tree + Pre-Masking** | Drain3 / Drain algorithm | Fast clustering ($O(1)$ amortized), automatic wildcard discovery (`<*>`), compact tree representation | Requires sensible regex pre-masking for variable tokens | **Chosen Approach** |
| **Character-Class Grouping** | `kbn-grok-heuristics` (`group_messages.ts`) | Stateless, no tree state, maps strings to character class buckets | Coarse grouping; does not produce parameterized templates with extraction slots | Rejected for template precision |
| **Fixed Regex Pattern Dictionaries** | Grok / Regex libraries | 100% human-verified patterns | Completely manual; cannot autonomously learn novel unparsed log lines | Baseline comparison |
| **LLM Semantic Clustering** | Vector embeddings + DBSCAN | Deep semantic clustering | Incurring embedding or LLM inference on the hot path or high-volume holding data violates cost/throughput limits | Infeasible |

## How to Run

1. **Run the 7-day simulation:**
   ```bash
   uv run python .planning/spikes/001-fingerprint-cardinality/simulate.py
   ```

2. **Launch the interactive dashboard and live matcher:**
   ```bash
   uv run python .planning/spikes/001-fingerprint-cardinality/server.py
   ```
   Open `http://localhost:8765` in your browser.

3. **Test a raw log line via API:**
   ```bash
   curl -s -X POST http://localhost:8765/api/match \
     -H "Content-Type: application/json" \
     -d '{"source": "linux-syslog", "message": "Jun 14 15:16:01 combo sshd(pam_unix)[19939]: authentication failure; logname= uid=0 euid=0 tty=NODEVssh ruser= rhost=218.188.2.4"}'
   ```

## What to Expect
- **Sharp saturation curve:** The vast majority of distinct templates appear in the first 12–24 hours (the warm-up phase).
- **Asymptotic level-off:** By hour 24, total cumulative distinct fingerprints plateau at ~141. By hour 168, total cumulative fingerprints reach only 156 across 108,652 events.
- **Post-warmup hit rate:** $\mathbf{99.98\%}$ (well above the proposed $\ge 99.0\%$ pass threshold).
- **Hourly new fingerprint rate:** Averages $\mathbf{0.09/\text{h}}$ for Linux syslog, $\mathbf{0.01/\text{h}}$ for Apache, and $\mathbf{0.0/\text{h}}$ for HDFS. Peak perturbation at hour 72 (simulated service upgrade) generated only 2 new fingerprints in that hour (well below the $\le 20/\text{h}$ approval limit).

## Investigation Trail
1. **Initial Exploration with Raw Logs:**
   - Evaluated Drain3 directly on raw Loghub datasets (`Linux_2k.log`, `Apache_2k.log`, `OpenSSH_2k.log`, `HDFS_2k.log`).
   - Discovered that leading variable timestamps (e.g. `Jun 14 15:16:01` or `[Sun Dec 04 04:47:44 2005]`) create superfluous prefix branches in Drain trees if not masked or stripped.
2. **Pre-Masking Architecture:**
   - Implemented regex pre-masking for IPv4 addresses, UUIDs, hex pointers, bracketed PIDs (`[<PID>]`), numbers, and file paths.
   - 2,000 Linux syslog lines distilled into 61 canonical templates; 2,000 Apache lines distilled into 6 canonical templates.
3. **Full 168-Hour Multi-Source Simulation:**
   - Generated a 7-day timeline with diurnal volume cycles (peak vs night) and simulated real-world dynamic parameter mutations (IPs, PIDs, session IDs, usernames).
   - Injected perturbations at hour 72 (database connection exhaustion and FastCGI errors) and hour 120 (vulnerability probe).
   - Results: Distinct fingerprints flattened to 156 total. Hourly hit rate stayed at 99.98% post-warmup.
4. **Interactive Dashboard & Live Matcher:**
   - Created `server.py` serving a dashboard on port 8765 with canvas charts and real-time matcher latency measuring ~35–65 $\mu s$ per lookup.

## Results
- **Verdict:** **VALIDATED ✓**
- **Empirical Evidence:**
  - Total events simulated: **108,652**
  - Post-warmup events (hours 24..167): **92,942**
  - Post-warmup cache hits: **92,923**
  - Post-warmup hit rate: **99.98%** (Pass criterion: $\ge 99.0\%$)
  - Cumulative distinct fingerprints: **156**
  - Max new fingerprints in any post-warmup hour: **2/h** (Pass criterion: $\le 20/\text{h}$)
  - Average new fingerprints per hour: **0.03/h**
- **Surprises & Boundary Conditions:**
  - Masking is essential: Without timestamp and PID masking, Drain still groups events but incurs a 2.5–3.0% hit-rate penalty during early clustering.
  - Novel perturbations (software deployments) produce small, discrete step increases in fingerprints (+2 to +3 FPs) that immediately stabilize into new high-hit-rate templates.
  - Human approval bandwidth: At 0.03 new fingerprints/hour in steady state, a human operator in LogstashUI will review fewer than 1 rule/day for approval.
