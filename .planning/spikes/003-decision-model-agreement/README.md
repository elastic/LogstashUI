# Spike 003 — decision-model agreement (H3)

**Validates:** given person-written flow descriptions, the EIS decision model puts each kind of event (fingerprint)
in the right flow and flags sensitive data, the same way every time. Design:
`intent-decision-layer-cached-model-decisions-design-2026-12-18` §8 H3, reworked 2026-12-19 for data-handling flows.

**Status (2026-12-19): scorer PROVEN; one exploratory model run against draft labels (below).** The labelled set is Claude's draft and awaits MA's corrections.
No model answers exist yet.

## Why a model, and why only with a cache (MA, 2026-12-19)

Hand-written filters (OTel processors, Logstash conditionals) need the shape of the data known in advance, and a
separate definition per input. They are written either for broad groups, which leaks, or in detail, which is
brittle. Add many producers, microservices, vibe-coded services and many ways of sending, and they become a mess. A
model handles grey areas and "it depends" cases, but costs too much latency and money to run per event on monitoring
or security data.

The cache changes that. A decision is made once per **kind** of event, not per event. Spike 001 found 446 kinds in
14.6M OTel events. The criteria live in the flow descriptions, the same for HTTP, OTel or syslog, and deterministic
code applies the cached answer.

## Files

| File | What |
|---|---|
| `score.py` | Scores model answers against the labelled set. Exit 0 = H3 PASS. |
| `fakes.py` | Fake answerers in the same answer shape the model runner will write: an oracle (must pass) and 11 mutants. |
| `test_score.py` | Mutation matrix: each fake must fail **exactly** the bars listed, plus 6 targeted behaviour tests. |

The labelled set lives in the vault (`LogstashUI/h3-labelled-set-2026-12-19.json`, notes in
`h3-labelled-set-draft-2026-12-19.md`), because it holds raw lab log lines. Set `H3_FIXTURE` to point elsewhere.
A missing fixture is an error, never a skip.

```
cd .planning/spikes/003-decision-model-agreement
uv run --project ../../.. python -m pytest -q -c /dev/null -p no:cacheprovider test_score.py
uv run --project ../../.. python score.py <fixture.json> <answers.jsonl> [--mode predicate|choice] [--accept-alt]
```
(`-c /dev/null` keeps the repo's Django/coverage pytest settings out of the run.)

## What is scored

- **Per call,** the final flow is the first flow, in the person-written order, whose yes/no probability is ≥ 0.5
  (`--mode predicate`). Or the single choice, if its confidence is ≥ 0.5 (`--mode choice`). Otherwise UNKNOWN.
- **Sensitive data** is yes at ≥ 0.8, no at ≤ 0.2, UNKNOWN in between.
- **Per fingerprint,** the answer is a strict majority of its 9 calls (3 draws × 3 runs), else UNKNOWN. UNKNOWN never
  agrees, except on rows labelled as accepting it.

| Bar | Pass at |
|---|---|
| Flow agreement, averaged per flow | ≥ 90% |
| Security recall | 100% |
| Sensitive-data recall | ≥ 95% |
| Stability: all 9 calls agree, not UNKNOWN | ≥ 95% |
| Group consistency: same-meaning groups agree, not UNKNOWN | 100% |

## Proof the scorer can fail (2026-12-19)

**Mutation matrix:** 30 tests pass on the real scorer. Each fake fails exactly its intended bars, in both modes.
Every bar has a fake that fails **it alone**:

| Bar | Fake that fails it alone |
|---|---|
| per-flow agreement | `swap_platform_debug`, `miss_rare_flow` (raw agreement 92% would pass; per flow 86% fails) |
| security recall | `security_miss` |
| sensitive recall | `sensitive_miss` |
| stability | `unstable`, `flip_one_draw` |
| group consistency | `group_split` |

`constant` (always "business") has perfect stability and group consistency, and is caught only by agreement and
security recall. That is why stability can't be the only bar.

**The scorer itself was broken 10 ways and the tests went red each time**, at the test meant to catch it:
- security recall reading another flow;
- stability counting all-UNKNOWN as stable;
- groups counting all-UNKNOWN as consistent;
- per-flow agreement replaced by raw agreement;
- the person-written order replaced by the highest probability;
- majority replaced by plurality;
- UNKNOWN-acceptable rows ignored;
- the sensitive threshold ignored;
- `alt:` always accepted;
- a short run scored instead of refused.

**What the proof found:**
- **Four of the 10 scorer mutants survived at first.** That showed three missing tests (majority, order, the
  sensitive UNKNOWN band), a duplicated definition of a sensitive-data "hit", and no fake that missed a rare flow.
  All are fixed.
- **One fake was itself wrong.** A low-confidence answer made every other flow clear the threshold, so `security`
  won on order instead of UNKNOWN.
- **The UNKNOWN band for sensitive data was unreachable at a 0.5 threshold.** The draft's sensitive-data question
  uses 0.8, which is now the default.

## Exploratory run, 2026-12-19: jina-decision-v1 against Claude's DRAFT labels

**This is not the H3 verdict.** The labels are Claude's unreviewed draft. The run shows where the boundary sits, so
the labels and flow descriptions can be corrected against something real.

`run_eis.py` made 576 calls (64 fingerprints × 3 draws × 3 runs) in 50 s, with latency p50 0.26 s and p95 0.32 s.
Outputs are in `output/`: answers hold fingerprint ids and probabilities only, and the score files are listed below.

| Rung | Yes/no per flow | One choice over all flows | Notes |
|---|---|---|---|
| 1 Noise vs signal | 74% | 77% | Error-sounding but benign lines go to ops (`llmRateLimitError … False`, Kafka "Unable to read…" at startup). Review-row dumps come back UNKNOWN |
| 2 Security recall | 90% | 90% | Each style misses one: yes/no misses `sshd:2` (session end), choice misses the scanner probes. **Taking security from either: 10/10**, with 1 false alarm (root cron job, which the labels already allow as an alternative) |
| 3 Flow, per flow | 77% (82% with alternatives) | 77% (83%) | Weak: debug (33–44%), access (44–56%). Strong: ops 100%, synthetic 100%, business 91% |
| 4 Sensitive data | 25% recall, 0 false alarms | (same question) | Catches visible values: emails 1.0, browser client IPs ~0.99. Misses data in attributes (the model can't see them), usernames, user IDs, and admin/root accounts |
| 7 Per input | OTel 80%, syslog 74% | OTel 63%, syslog 100% | |
| Stability | 80% | 91% | |
| Group consistency | 3 of 6 | 4 of 6 | S2 (recommendation) UNKNOWN, P2 (feature flags) split |

**What it says about the boundary:**
- **Security routing looks viable** with a recall-biased rule: send to security if either question style says so.
  This is the rung that matters most for "never drop".
- **Fine-grained flows and sensitive data don't hold as written.** Most misses trace to wording and policy, not
  model failure:
  - "debug" vs "business" for dumped review rows;
  - whether `admin`/`root` and internal IPs count as personal data;
  - attributes the model never sees.
- **That's cheap to iterate.** Editing a description and re-deciding 64 kinds of event takes 50 s, which is the
  flexibility the design claims. But tuning descriptions against these same 64 would overfit; a held-out set is
  needed.
- **Threshold sweep (yes/no style, alternatives accepted):** 0.2 gives 86% agreement and 100% security recall; 0.7
  gives 78%. A lower threshold helps, at the cost of more false alarms elsewhere.

**Correction to the earlier "nearly deterministic" claim:**
- On confident inputs, repeat calls differ by about ±0.002.
- On **borderline** inputs they don't. `accounting:1` gave 0.33 to 0.67 across 9 identical calls, in steps of about
  0.08, which looks like discrete sampling (mechanism unverified).
- So repeat-run instability is real exactly where answers are borderline. The design's re-decide and UNKNOWN
  handling has to expect it.

## Not done

- **Only jina-decision-v1 has been tried.** `typesafe-jev-1.14` is untested.
- **`sensitive_where` and the access-log status field are not scored yet.** Both need candidate locations listed
  per fingerprint, and the export has no attribute names.
- **Labels are Claude's draft.** 23 of 64 rows are marked unsure.
- **Not code-reviewed.**
