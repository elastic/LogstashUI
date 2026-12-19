---
spike: 001
idea: intent-decision-layer
name: fingerprint-cardinality
type: standard
validates: "Given multi-source unstructured log streams over time, when mined centrally for templates and fingerprinted (source identity + field-set hash + message template id), then after 24h warm-up cache hit rate is >= 99% and new fingerprints per hour per source remain <= 20/h"
verdict: INCONCLUSIVE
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

## Review 2026-12-18 (Claude) — verdict changed to INCONCLUSIVE

**Why the VALIDATED above does not hold.** `simulate.py` draws each event *with replacement* from a fixed pool of
7,997 Loghub lines for 168 simulated hours. The templates it can ever see are bounded by that pool, so a plateau
is guaranteed by construction. The only new content is 5 hand-written lines. A test that cannot fail is not
evidence for H1. Its masking rules and Drain settings are kept as they were.

**Real-order replay (`replay_real_order.py`).** Real logs replayed in their own time order, no resampling. A central
miner learns only from misses. Nodes match a frozen snapshot released every hour (`--release-hours 1`). Inputs:
this Mac's `/var/log/install.log` (133,552 events, 52.7 days, 27 sources) and `/var/log/jamf.log` (74,081 events,
13 months, 28 sources). Source = file + process. Outputs (counts only, no log text):
`output/real_order_*_R1.json`.

| Input | Hit rate after 24 h | Hit rate, established sources (> 7 days old) | New FPs/day, established | Worst burst (one source, one hour) | H1 as written |
|---|---|---|---|---|---|
| install.log | 98.61% | 98.12% | 12.24 | 46 (package_script_service, established) | FAIL |
| jamf.log | 99.05% | 99.47% | 1.07 | 54 (a script's first run); 16 once established | FAIL (burst only) |
| both | 98.14% | 98.70% | 4.79 | 66 | FAIL |
| **control:** 3 days of install.log repeated 6× | 99.99% | 100.00% | 0 | 5 | **PASS** |
| **mutation:** both, masking off | 97.86% | 98.40% | 6.11 | 66 | FAIL |

- **The harness can pass and fail.** The control gives PASS on repeated data. The same harness gives FAIL on real data.
- **Masking barely matters** (98.14% → 97.86%). Drain's similarity threshold absorbs most variable values.
  The masking mutation is a weak test of the metric. The control is the strong one.
- **Two different causes of failure:**
  1. **New sources arrive in bursts.** A script's first run gave 54 new templates in one hour. That is a
     source being onboarded, not churn. It is better handled as one batch decision when the source appears,
     which fits the LogstashUI onboarding flow, than as a per-hour budget.
  2. **Some sources never level off.** `package_script_service` relays arbitrary script output. It added templates
     for its whole life (Heaps slope 0.75 over the second half of install.log). Per-template decisions can't
     work for such a source. It needs a source-level policy.
- **Decision volume is not the constraint.** 12.24 (install.log) and 1.07 (jamf.log) new fingerprints/day on established sources are far under the EIS limit
  (600/min). The constraint is the **1–2% of established-source events that keep missing** and go to holding
  permanently, not just during warm-up.

**Limits of this evidence.** n = 1 machine. These are OS and device-management logs, not application or server
logs. The Drain settings are untuned (sim_th 0.5, depth 4). The H1 thresholds are the proposed ones from design
§8. This is a first reading, not a verdict on real customer data.

**Rung:** EXERCISED (real input, outputs above). The harness was shown able to pass (control) and to fail (real
data). No `/code-review` yet.

## Review 2026-12-18 (Claude), part 2 — RCA lab application logs: H1 PASSES

> **Superseded for OTel by part 5** (per-service re-export, 2026-12-19). The OTel rows below came from an export that
> lumped services; their `real_order_otel_*` outputs were replaced by `real_order_otel_per_service_*` and `_lumped_*`.

Same harness (`replay_real_order.py`, hourly frozen release, established = 72 h). Exported read-only from the lab
cluster (cloud) in `@timestamp` order with `lab_export/`. The data itself stays outside the repo.

| Input (14 days) | Events | Sources | Fingerprints | Hit rate, established | New FPs/day, established | Worst hour, one source | H1 |
|---|---|---|---|---|---|---|---|
| OTel demo, text bodies (`logs-generic.otel`) | 14,647,488 | 18 services (see note) | 436 | **99.999%** | 2.45 | 7 (per-file sources) / 10 (single bucket) | **PASS** |
| **mutation:** OTel demo, masking off | 14,647,488 | — | 766 | 99.985% | 22.0 | 93 | **FAIL** |
| Lab network syslog (`logs-udp.generic`) | 723,724 | 23 daemons | 82 | 99.86% | 1.80 | 14 | **PASS** |

- **Note on sources:** the exporter first misread `resource.attributes.service.name` (a dotted key), so all OTel
  rows landed in one source. Rerunning with each export file as its own source (A = cart; B = product-catalog +
  kafka; C = frontend-proxy + load-generator + product-reviews; D = the rest) gave identical fingerprint and hit
  totals, so the result doesn't depend on source grouping. The exporter is fixed for future runs.
- **Coverage:** 14.6M of 29.7M OTel records have `body.text`. The rest have structured or empty bodies, which are
  the easier case (§4.1) and were not replayed.
- **The masking mutation discriminates on OTel** (IDs, URLs and trace IDs are in the text) but not on syslog or the
  Mac logs. There, Drain's threshold absorbs the variables.
- **Warm-up:** OTel had 403 new fingerprints on day 1, then 0–13 a day. Syslog had 31 on day 1, then 0–7 a day,
  plus 30 on the last day (a change in the lab on 12-18, not yet explained).

**Across all three datasets:** application and service logs (OTel demo) and device syslog level off quickly and
pass H1 with a wide margin. OS and device-management logs fail. That failure comes from sources that relay
arbitrary text (`package_script_service`) and from new sources being onboarded in bursts, which is design R8 and
H1b, not steady-state churn.

**Bias to state:** the OTel demo runs a fixed synthetic workload (load-generator plus chaos flags), and the syslog
is mostly automated NETCONF/SSH polling. Both lean toward passing. Real customer production logs are still the
missing test.

**Rung:** EXERCISED on three real datasets. The harness passes the positive control and fails both the real Mac
logs and the OTel masking mutation. Reviewed in part 3.

## Review 2026-12-18 (Claude), part 3 — after `/code-review`: reran every replay

Fixes in `replay_real_order.py`, then all 9 replays rerun. The figures in the tables above are the rerun values:
- **The established new-FP rate now divides by each source's own established time.** It used one global window,
  which understated churn for sources that appeared late. Mac figures rose: install 9.74 → 12.24, jamf 0.70 →
  1.07, both 1.82 → 4.79, masking off 2.32 → 6.11. Syslog went 1.45 → 1.80. OTel stayed at 2.45. The new figure
  `established_sources_new_fp_per_source_day` is also written.
- **The Heaps slope is sampled on every event,** not only on misses. "Unknown" is now null, not 0. install.log's
  second-half slope is 0.75 (was 0.70). OTel's is 0.042 over 2,931 curve points.
- **Masking:**
  - the masks are written with ASCII lookarounds;
  - whitespace is folded with the same class the node uses;
  - ISO timestamps keep their UTC offset;
  - BSD year rollover fires only on a Dec→Jan wrap.

  None of these changed a fingerprint count, hit rate or worst burst on any dataset.
- **Exporter:** it now prints `skipped_no_message`. A one-day check came out at written + skipped = the ES|QL
  count exactly (4,937 + 4,453 = 9,390). The ES client refuses anything that isn't a search, ES|QL or PIT call.

No verdict changed: OTel and syslog PASS, Mac logs FAIL, control PASS, mutations FAIL. **Rung:** PROVEN for the
harness (the control passes, mutations fail) and REVIEWED.

## Review 2026-12-19 (Claude), part 5 — OTel per service, and generalizations counted as decisions (R10)

**Why:** the goldfish review found two open questions:
- OTel had never been replayed with one source per service. The best split ran 12 services as one source.
- Template generalizations, where Drain widens a template under the same ID (R10), were counted only as a total.

**What changed:**
- `lab_export/export_otel.sh` now runs one export stream per service. The fixed exporter tags each row
  `otel:<service.name>`. The re-export covers 16 services (the other 2 have no text bodies) and 14,647,783 records
  over a 14-day window ending 2026-12-19.
- `replay_real_order.py` now also reports, per source and per hour, **decision events**: new fingerprints plus
  generalizations. It writes `H1_counting_generalizations(R10)` next to `H1`, and a `per_source` table.

| Input | Sources | FPs | Generalizations | Hit, established | New / source-day | Worst hour (new) | Worst hour (+ gen.) | H1 | H1 with R10 |
|---|---|---|---|---|---|---|---|---|---|
| OTel, per service | 16 | 446 | 227 | 99.999% | 0.153 | 7 (cart) | 7 | **PASS** | **PASS** |
| OTel, same data, lumped into 1 source | 1 | 446 | 227 | 99.999% | 2.455 | 10 | 11 | PASS | PASS |
| **mutation:** OTel per service, no masking | 16 | 773 | 643 | 99.993% | 1.381 | **90 (load-generator)** | 115 | FAIL | FAIL |
| mutation: same, lumped | 1 | 773 | 643 | 99.993% | 22.091 | 95 | 129 | FAIL | FAIL |
| Lab network syslog | 23 | 82 | 27 | 99.86% | 0.095 | 14 (mgd) | **24 (mgd)** | PASS | **FAIL** |
| Mac install.log | 27 | 1,008 | 259 | 98.12% | 0.451 | 46 | 61 | FAIL | FAIL |
| Mac jamf.log | 28 | 630 | 94 | 99.47% | 0.038 | 54 (16 once established) | 59 | FAIL | FAIL |
| Mac, both | 55 | 1,638 | 353 | 98.70% | 0.087 | 66 | 78 | FAIL | FAIL |
| **control:** 3 days × 6 | 15 | 450 | 89 | 100.00% | 0 | 5 | 5 | PASS | PASS |

**What it shows:**
- **OTel passes per service with margin.** The worst source-hour is 7 against a limit of 20.
- **Source granularity barely matters for OTel.** On the same data, the per-service and lumped runs have identical
  fingerprint and generalization totals: no template collides across services. Only the per-hour maximum moves
  (7 vs 10).
- **The no-masking mutation fails on a single service** (load-generator: 90 new fingerprints in one hour on day 8),
  not on a sum across services. The goldfish concern that this FAIL was an artifact of lumping is answered: it
  isn't.
- **R10 changes one verdict: syslog.** `mgd` had 14 new fingerprints plus 10 generalizations in one hour on day 14
  (24 > 20). The day-14 change in the lab is still unexplained. The control passes under R10, so the new measure
  can pass.
- **Generalizations outnumber new fingerprints after warm-up.** OTel after day 1: 34 new, 46 generalized.
  Per established source-day: 0.153 new vs 0.364 decision events. Counting only new IDs, as H1 did, understates
  decision volume by roughly 2×.
- **New / source-day replaces the combined "new/day".** That figure was ill-defined when sources span different
  periods (52 vs 404 days on the Mac).
- **The Mac logs are live and grew.** install.log is now 133,702 events (was 133,552). Verdicts are unchanged.

**Rung:** EXERCISED and PROVEN. The control passes and the no-masking mutation fails under both measures, and the
re-export's written + skipped counts are logged per service. Not yet reviewed.
