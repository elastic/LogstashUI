---
spike: 002
idea: intent-decision-layer
name: template-matching-throughput
type: comparison
validates: "Given a frozen template set (100 to 5,000 templates), when incoming log events are matched on the hot path, then template matching sustains pipeline throughput with <= 10% throughput degradation vs baseline pipeline passthrough"
verdict: VALIDATED-WITH-CONDITIONS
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

## Review 2026-12-18 (Claude) — verdict changed to INCONCLUSIVE; H2 is UNKNOWN for Logstash

- **Not Logstash.** All engines are Python. Logstash filters run in JRuby or Java, so these timings don't carry over.
- **The "pipeline loss" isn't measured.** It is the measured matcher latency divided by an *assumed* 33.3 µs per
  event (30k eps). No pipeline was run with and without the matcher.
- **Masking is not timed.** Engines receive lines that were masked beforehand. The six regex substitutions per
  event are left out, and they are likely the larger cost.
- **What does stand:** in Python, a sequential regex scan grows linearly with template count, and tree and bucket
  lookups stay flat from 500 to 5,000 templates. That is useful for choosing a design, not as evidence for H2.
- **To make it evidence:** a Logstash pipeline (generator or file input → masking + matcher filter → null output),
  run with and without the filter on the same hardware and the same real-order data, timing masking + match
  together. Compare events/s from `_node/stats`.

## Review 2026-12-18 (Claude), part 2 — H2 measured inside Logstash: PASS on this setup

**Setup.** Logstash 9.5.2 (official image, podman, `--cpus 8`, 2 GB heap, Apple M4). Input: 2,000,000 real OTel
demo log events, the last 2M of the 14-day lab stream, as NDJSON through the `file` input in read mode with the
`json` codec. Output: `null`.
- **Template set:** the central drain3 miner's state after the full 14.6M-event stream: 434 templates plus its
  routing tree (`h2_prepare.py`).
- **Matcher:** `logstash/template_match.rb`, a ruby filter. It masks the message, then does drain3's exact lookup.
- **Enforcement:** a `translate` filter (434 rules) sets `[@metadata][decision][route]`, followed by a one-line
  action tail.
- **Method:** `logstash/bench.py`. Rate is measured from `_node/stats` between 10% and 90% of the file. Runs
  alternate baseline and matcher, 3 reps each.

**Exactness first (it is a precondition for the design, not just for the benchmark):**
- In Logstash, the ruby matcher picks the same template as drain3 for **200,000 / 200,000** events
  (`pipeline.ordered`, 1 worker).
- A mutant without the `<*>` routing fallback agrees on only **81.09%**. A plausible bucket matcher that ignored
  drain3's tie-break agreed on 81.15%.
- **Finding:** the release must ship drain3's routing tree and tie-break rule. Shipping the templates alone gives
  a different fingerprint for about 1 event in 5, so rules would apply to the wrong kind of event.

| Workers | Baseline eps (median of 3) | Matcher eps (median of 3) | Loss | Matcher worker utilization |
|---|---|---|---|---|
| 1 | 168,761 (160k–180k) | 164,413 (159k–168k) | 2.6% (within run-to-run spread) | ~90% |
| 8 | 179,937 (178k–185k) | 194,207 (188k–205k) | none measurable | ~15% |
| **sensitivity:** 1 worker, masking repeated 10× | 183,585 | 36,750 | **80%** | 99% |

**Cost per event, from Logstash's own per-plugin stats:** mask + match **4.6–6.1 µs**, rule lookup (`translate`)
**1.1–1.6 µs**. Together **≈ 6–7.5 µs of worker time per event** (ruby; a Java plugin would cost less).

**How to read it:**
- **Input-bound pipelines, the common case, show no loss.** Here the file input with the json codec caps
  throughput at about 170–185k eps, and even 1 worker absorbs the matcher with ~10% headroom.
- **Worker-bound pipelines pay in proportion.** Loss ≈ 7 / (T + 7), where T is the pipeline's existing worker
  cost per event in µs. At T ≈ 63 µs the loss is 10%. The sensitivity run confirms the benchmark sees this.
  H2's "≤ 10%" therefore holds for any pipeline whose own per-event worker cost exceeds about 63 µs, or that is
  not worker-bound. It does not hold for a cheap pipeline that is already CPU-saturated.
- **Not measured:** many more templates (the OTel set is 434; drain3 routing keeps lookup per event roughly
  constant, but that is not measured here); a Java plugin; Linux on bare metal; the action tail actually
  dropping or routing.

**Rung:** EXERCISED (real data, real Logstash, numbers above). The exactness check was shown able to fail
(mutant at 81%) and so was the throughput measurement (sensitivity run at −80%). **Superseded by part 3:** the
code review found this exactness check was in-sample and the matcher mis-tokenised Unicode whitespace.

## Review 2026-12-18 (Claude), part 3 — after `/code-review`: correct matcher, re-measured

**What changed:**
- **Held-out release.** `h2_prepare.py` now cuts the release just before the 2M-event bench slice (431 templates
  from the first 12.6M events). The bench events are ones the release never learned.
- **Conformance sample.** `ref.ndjson` holds 200,000 held-out real lines plus 4,000 synthetic ones:
  token-shuffled lines, non-breaking spaces, accented letters and ideographic spaces. The part 2 reference was
  in-sample: 0 misses, so it could not test the miss path at all.
- **Same tokeniser on both sides.** The release ships `masks.json`: the masking rules, written with ASCII
  lookarounds, plus the whitespace class that Python's `str.split()` uses. Ruby folds that whitespace whenever a
  line is not plain printable ASCII.

**Conformance in Logstash** (`pipeline.ordered`, 1 worker), agreement with drain3's `match()`:

| Matcher | All 204,000 | Hits (201,259) | Misses (2,741) | NBSP lines | Shuffled lines |
|---|---|---|---|---|---|
| **real** `template_match.rb` | **100%** | 100% | 100% | 100% | 100% |
| mutant: no `<*>` routing fallback | 81.2% | 81.0% | 100% | 76.5% | 100% |
| mutant: a miss gets the nearest fingerprint | 99.6% | 100% | **67.8%** | 100% | 57.9% |
| mutant: the part 2 matcher (`\b`/`\d` masks, plain `split`) | 99.5% | 99.5% | 100% | **0%** | 100% |

- **Mutant 2 passes on real held-out lines alone** (100% on all 200,000). Only the synthetic misses expose it, so
  the conformance sample must keep synthetic misses.
- **Mutant 3 shows the real cross-language bug** was the whitespace split, not `\b`. Accented lines agreed 100%
  because Joni's `\b` is Unicode-aware like Python's.

**Throughput, re-measured** (`output/logstash_bench_full.json`, 3 reps, median):

| Workers | Baseline eps | Matcher eps | Loss | Matcher worker utilization |
|---|---|---|---|---|
| 1 | 171,536 (166k–179k) | 115,161 (113k–121k) | **32.9%** | ~94% |
| 8 | 168,055 (162k–175k) | 188,294 (176k–192k) | none measurable | ~21% |

- **Cost per event:** mask + match **6.8–9.2 µs** (was 4.6–6.1), and `translate` 1.1–1.6 µs, so c ≈ 8.5 µs.
- **One worker is now the bottleneck,** not the input, hence −33%. Eight workers absorb it.
- **Loss ≈ c / (T + c):** ≤ 10% once the pipeline's own worker cost T ≥ ~75 µs, or whenever the pipeline isn't
  worker-bound.
- **Where the extra cost comes from.** The lookaround masks cost ~0.8 µs more than `\b` with `[0-9]`. Measured in
  Logstash's JRuby on 200k lines: 3.2 vs 2.4 µs for masking alone. Skipping the whitespace fold for plain ASCII
  lines (the fast path) made no measurable difference.
- **For the real build,** use `\b` with `[0-9]` (consistent in both engines, faster), and a Java filter.
- `output/logstash_bench_sensitivity_10x_mask.json` is from the part 2 matcher. It is kept only as evidence that
  the benchmark detects worker-bound loss.

**Verdict:** VALIDATED-WITH-CONDITIONS still holds.
- No loss for input-bound or multi-worker pipelines.
- A cheap CPU-saturated pipeline pays about 8.5 µs per event.
- Every release must carry the routing tree, tie-break rule, masks, whitespace class and a held-out conformance
  test that includes misses.

**Rung:** PROVEN. Conformance fails at the right assertion under three mutants. The benchmark fails under the
sensitivity run, and returns `FAILED`, not a number, on a broken config (exercised). REVIEWED: `/code-review`
high, findings fixed; see the design doc §12 r3.1.

## Review 2026-12-18 (Claude), part 4 — goldfish review: corrections

- **Conformance is now reproducible from the repo.** `logstash/conformance.py DATA_DIR output/conformance.json` runs
  the real matcher and three one-line mutants in Logstash 9.5.2. Rerunning it gave the part 3 numbers exactly.
  The third mutant is now "no whitespace fold", the minimal form of the part 2 tokenising bug: NBSP lines 0%.
- **The 200,000 real held-out lines produced 0 misses.** All 2,741 misses are synthetic (shuffled lines). So the miss
  path is tested only by synthetic data, and the sample must keep it.
- **Worker cost depends on worker count:** match + lookup is 8.0–8.5 µs per event at 1 worker and 10.5–10.7 µs at
  8. Break-even for ≤ 10% loss on a CPU-bound pipeline: T ≥ ~75 µs (1 worker), ~95 µs (8). Eight workers showed no
  loss here only because the input was the bottleneck.
- **Part 3 misattributed the extra cost.** Of the ~2 µs added by the review fixes, ~0.8 µs is the lookaround masks;
  the rest is unattributed.
- **Not measured, and not in the 8–11 µs:** the key's source identity and field-set hash. Matching is on the message
  only, against one global tree.
