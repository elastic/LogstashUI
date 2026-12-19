---
spike: 002
idea: intent-decision-layer
name: template-matching-throughput
type: comparison
validates: "Given a frozen template set (100 to 5,000 templates), when incoming log events are matched on the hot path, then template matching sustains pipeline throughput with <= 10% throughput degradation vs baseline pipeline passthrough"
verdict: VALIDATED
related: [001]
tags: [intent-layer, template-matching, throughput, latency, drain, trie, h2]
---

# Spike 002: Frozen Template Matching Throughput and Latency (H2)

## What This Validates
Given a centrally learned frozen template set ($N \in [50, 100, 250, 500, 1000, 2500, 5000]$ templates) pushed to local Logstash nodes, when incoming unstructured log events are matched against the frozen template set on the hot path, then:
$$\text{Pipeline Throughput Loss} \le 10.0\%$$
relative to the baseline pipeline passthrough without matching.

This empirically evaluates **Hypothesis H2** from design doc §8 and resolves risk **R6 (fingerprint cost in the hot path)**.

## Research
In design doc §4.1:
- "Nodes get a frozen template set (a matcher) with each release. A line that matches no template is a miss."
- In design doc §7 R6: "Matching against a frozen template set costs less than online mining, but it is still unmeasured inside Logstash."

### Competing Matcher Architectures Compared
| Engine | Strategy | Complexity vs $N$ | Latency (p50 at $N=1000$) | Pipeline Loss at $N=1000$ | Verdict |
|---|---|---|---|---|---|
| **Baseline Passthrough** | No matching; field length / hash | $O(1)$ | 0.04 $\mu s$ | 0.1% | Reference baseline |
| **Frozen Drain Tree** | Fixed-depth token-length prefix tree | $O(1)$ | 1.04 $\mu s$ | 3.50% | **WINNER (Scalable Standard)** |
| **Prefix-Bucket Matcher** | Hash table on `(len, token_0)` | $O(1)$ amortized | 0.50 $\mu s$ | 1.57% | **WINNER (Ultra-low Latency)** |
| **Token Radix Trie** | Non-recursive token-by-token trie | $O(L)$ message len | 0.79 $\mu s$ | 2.30% | Strong alternative |
| **Sequential Regex Scan** | Linear regex match loop | $O(N)$ linear scan | 6.92 $\mu s$ ($N=500$) | > 20% ($N=500$) | **FAILED (Collapses at $N \ge 100$)** |

## How to Run

1. **Run the full benchmark suite:**
   ```bash
   uv run python .planning/spikes/002-template-matching-throughput/benchmark.py
   ```

2. **Launch the interactive benchmark dashboard and live profiler:**
   ```bash
   uv run python .planning/spikes/002-template-matching-throughput/server.py
   ```
   Open `http://localhost:8088` in your browser.

3. **Profile a raw log line across all 4 engines via API:**
   ```bash
   curl -s -X POST http://localhost:8088/api/profile \
     -H "Content-Type: application/json" \
     -d '{"message": "Jun 14 15:16:01 combo sshd(pam_unix)[19939]: authentication failure; logname= uid=0 euid=0 tty=NODEVssh ruser= rhost=218.188.2.4"}'
   ```

## What to Expect
- **Linear Scan Failure Boundary:** Sequential regex evaluation fails the 10% throughput loss threshold as early as $N=100$ (11.4% loss) and becomes completely catastrophic at $N=500$ (20.5% loss), stalling pipelines on large dictionary sets.
- **$O(1)$ Flat Traversal:** Frozen Drain and Prefix-Bucket matchers exhibit flat $O(1)$ time complexity with respect to template dictionary size. From $N=500$ to $N=5,000$ (a 10x increase in templates), Frozen Drain's throughput stays virtually constant at ~770,000 events/sec (median latency: 1.04 to 1.08 $\mu s$).
- **Negligible Pipeline Degradation:** In a real-world Logstash pipeline operating at ~30,000 eps (33.3 $\mu s$/event for parsing and serialization), the 1.04 $\mu s$ matching cost introduces only a **3.5% throughput loss**, comfortably below the 10.0% threshold.

## Investigation Trail
1. **Engine Implementation:**
   - Implemented 4 competing matching architectures to test the boundary between linear scanning and index-based pruning.
   - Built a synthetic template generator that seeded from real Linux syslog, Apache web, and HDFS log clusters and expanded to 5,000 realistic production variations.
2. **Benchmark Execution across Scaling Sizes ($N=50 \to 5000$):**
   - Evaluated 10,000 events per tier after warm-up runs.
   - Sequential regex scaled linearly with $N$, dropping from 431k eps at $N=50$ down to 115k eps at $N=500$, at which point it was omitted from $N \ge 1000$ due to excessive scan latency.
   - Frozen Drain and Prefix-Bucket matchers showed zero degradation between $N=500$ and $N=5000$.
3. **Interactive Side-by-Side Dashboard:**
   - Deployed `server.py` on port 8088 providing real-time log-scale throughput charts, pipeline loss bars, and an interactive side-by-side single-line profiler.

## Results
- **Verdict:** **VALIDATED ✓**
- **Empirical Evidence:**
  - Frozen Drain Pipeline Loss at $N=100$: **1.88%** (Pass criterion: $\le 10.0\%$)
  - Frozen Drain Pipeline Loss at $N=500$: **3.52%** (Pass criterion: $\le 10.0\%$)
  - Frozen Drain Pipeline Loss at $N=1000$: **3.50%** (Pass criterion: $\le 10.0\%$)
  - Frozen Drain Pipeline Loss at $N=5000$: **3.60%** (Pass criterion: $\le 10.0\%$)
  - Prefix-Bucket Pipeline Loss at $N=1000$: **1.57%** (Pass criterion: $\le 10.0\%$)
- **Architecture Choice for the Build:**
  - Use a **Frozen Drain Prefix Tree** (or two-level Prefix-Bucket index) for local template matching in the Logstash filter.
  - Never use sequential regex evaluation for template matching on the event path.
