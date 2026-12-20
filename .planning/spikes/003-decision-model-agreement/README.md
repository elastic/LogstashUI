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
| `test_score.py` | Mutation matrix: each fake must fail **exactly** the bars listed, plus targeted behaviour tests. |
| `run_eis.py` | Asks an EIS endpoint (decision, or chat asked for JSON) about every fingerprint; writes answers. |
| `test_run_eis.py` | Chat-reply parser: wrapped, malformed and out-of-range replies. |
| `compare.py` | Several models side by side, or `--rows` one row per model. |
| `fetch_attrs.py` | Fetches examples with record attributes per OTel fingerprint into `<fixture>-attrs.json` (vault). Never overwrites an existing file without `--force`. |
| `refetch_rows.py` | Next fixture version: re-fetches only rows whose examples fail the template match, cannot be checked, or do not show the attribute the row's label names (labels from `--base` are applied first); writes a subset for `run_eis.py`. |
| `splice_answers.py` | Replaces the re-fetched rows' answers in an answers file with a rerun's; the rerun must hold exactly the same (draw, run) calls, each once. |
| `test_fetch_attrs.py` | Template matching (non-empty masks, mask names as in the miner), search phrases (next phrase when one finds only other templates), point-in-time paging on an index that is still ingesting, rendering caps, key cap, id-like values, example check, safe writes, no-overwrite, splice. |
| `test_compare.py` | `--rows` shows strict and +alt, and sensitive counts by the scorer's rule. |

The labelled set lives in the vault (`LogstashUI/h3-labelled-set-2026-12-19.json`, notes in
`h3-labelled-set-draft-2026-12-19.md`), because it holds raw lab log lines. Set `H3_FIXTURE` to point elsewhere.
A missing fixture is an error, never a skip.

```
cd .planning/spikes/003-decision-model-agreement
uv run --project ../../.. python -m pytest -q -c /dev/null -p no:cacheprovider test_score.py test_run_eis.py test_compare.py test_fetch_attrs.py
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

## Second model, 2026-12-19: typesafe-jev-1.14 on the same set (same draft labels)

Same request format, 576 calls in 50 s. Outputs: `output/typesafe-jev-1.14_*`.

| Measure | jina yes/no | jina choice | typesafe yes/no | typesafe choice |
|---|---|---|---|---|
| Noise vs signal | 74% | 77% | 74% | 78% |
| Security recall | 90% | 90% | **100%** (2 false alarms) | 90% |
| Flows, per flow (with alternatives) | 77% (82%) | 77% (83%) | 69% (72%) | **80% (83%)** |
| Sensitive recall | 25% | 25% | **67%** | 67% |
| Stability | 80% | 91% | 78% | 88% |
| Group consistency | 3/6 | 4/6 | 4/6 | 4/6 |

**Taking security from either question style gives 10/10 on both models.** False alarms: jina 1, typesafe 2.

**Sensitive data: the models fail in opposite directions.**

| Model | Rows with sensitive data (yes / unsure / no) | Rows without (yes / unsure / no) |
|---|---|---|
| jina | 6 / 2 / **16** | **0** / 0 / 40 |
| typesafe | 15 / 9 / **0** | 1 / **26** / 13 |

- **jina's "yes" is reliable, its "no" is not.** It under-calls.
- **typesafe's "no" is reliable,** in 13 cases with none wrong. It also infers personal data from placeholder names,
  e.g. `userId={userId}`. But it is unsure on 26 of 40 rows with nothing sensitive. Under the design, unsure means
  redact by default, so it would be safe but over-redact.
- On this small set, "yes if jina says yes, no only if typesafe says no" would combine their strengths. That is
  untested and not a result.

**Misses shared by both models, both styles, with alternatives accepted** (5):
- `kafka:108`: "Unable to read the broker epoch" at normal startup;
- `product-reviews:8`: `llmRateLimitError feature flag: False`;
- two review-row dumps;
- one LLM-response line.

These point at the **labels or flow descriptions**, not at either model: error words without a failure, and what
"debug" means. Correct those before comparing models further.

**Model-specific:**
- typesafe's yes/no style puts access logs with a `python-requests` user agent into `synthetic`. That's arguably
  true of the demo, whose traffic all comes from the load generator, but it breaks the "label as a real deployment"
  convention.
- jina leaves the recommendation requests UNKNOWN.

**Repeat-call variation on the same input:**
- typesafe: median 0.01, max 0.15;
- jina: median 0.00, max 0.54.

So typesafe varies a little everywhere, while jina is exact on confident inputs and jumps on borderline ones.

## Third model, 2026-12-19: typesafe-jev-1.13 (same set, same draft labels)

576 calls in 51 s. Outputs: `output/typesafe-jev-1.13_*`. It behaves like 1.14 and is slightly weaker on flows.

| Measure | 1.13 yes/no | 1.13 choice | (1.14 choice) | (jina choice) |
|---|---|---|---|---|
| Noise vs signal | 70% | 76% | 78% | 77% |
| Security recall | 100% (1 false alarm) | 90% | 90% | 90% |
| Flows, alternatives accepted | 71% | 80% | 83% | 83% |
| Sensitive recall | 63% | 63% | 67% | 25% |
| Stability | 75% | 86% | 88% | 91% |

- **Security from either question style: 10/10** on all three models.
- **Sensitive data:** the same pattern as 1.14. It never wrongly says no (14 yes, 10 unsure, 0 no on rows with
  sensitive data), and never says yes on clean rows, but is unsure on 23 of 40 clean rows.
- **4 misses are shared by all six model × question-style runs:** `kafka:108`, `product-reviews:8` and two
  review-row dumps. These are now the strongest signal that those labels or the "debug" description need
  correcting.

## Chat models, 2026-12-19 (same set, same draft labels)

**Chat models can't take decision questions.** `run_eis.py` asks a `*-completion` endpoint for the same answers as
JSON (`chat_body`, `parse_chat`). A malformed reply is retried, then the run fails; nothing is filled in.
- **Their probabilities are self-reported estimates,** not computed scores. Thresholds don't mean the same thing as
  for the decision models.
- **Their prompt also differs.** It lists the flows with their descriptions in one block, where the decision models
  get each as a separate question.

`compare.py --rows` prints one row per model, with flows for **both** question styles (`p` yes/no / `c` choice).
**Strict** counts only the label. **+alt** also counts Claude's draft alternatives, which MA has not approved, so
strict is the figure to read. Security counts a row if either style says security. The sensitive columns are
score.py's own per-row answers: the majority of 9 calls, yes ≥ 0.8, no ≤ 0.2.

**Corrected after code review, 2026-12-19.** An earlier version of this section quoted only +alt flows, from each
model's better style ("86–91%"). The figures below replace it.

| Model | p50* | Flows strict p/c | +alt p/c | Noise/signal p/c | Security (either) | False alarms | Sensitive rows y/?/n | Clean rows y/?/n | Stable p/c |
|---|---|---|---|---|---|---|---|---|---|
| jina-decision-v1 | 0.26 s | 77/77% | 82/83% | 74/77% | 10/10 | 1 | 6/2/16 | 0/0/40 | 80/91% |
| typesafe-jev-1.14 | 0.25 s | 69/80% | 72/83% | 74/78% | 10/10 | 2 | 15/9/0 | 1/26/13 | 78/88% |
| typesafe-jev-1.13 | 0.26 s | 70/77% | 71/80% | 70/76% | 10/10 | 1 | 14/10/0 | 0/23/17 | 75/86% |
| Claude Sonnet 5.5 | 1.2 s | 83/77% | 91/85% | 81/78% | 10/10 | 0 | 6/14/4 | 0/2/38 | 84/86% |
| gpt-oss-120b | 2.0 s | 77/77% | 83/85% | 81/80% | 9/10 | 0 | 5/18/1 | 0/2/38 | 80/86% |
| GPT-6.2 sol | 2.0 s | 77/80% | 86/88% | 78/81% | 9/10 | 1 | **24/0/0** | **0/3/37** | 91/**98%** |
| Claude Haiku 5.5 | 2.8 s | 80/77% | 88/85% | 80/78% | 9/10 | 0 | 15/9/0 | 0/7/33 | 89/84% |
| GPT-5.4 mini | 3.1 s | 84/82% | 91/90% | 83/83% | 9/10 | 1 | 22/2/0 | 5/11/24 | 88/89% |
| Gemini 3.8 Flash | 7.7 s | 83/82% | 91/89% | 83/83% | 10/10 | 0 | 23/1/0 | 1/1/38 | 89/95% |
| *Ceiling:* GPT-5.4 | 5.4 s | 82/82% | 88/88% | 83/83% | 9/10 | 0 | 22/2/0 | 0/8/32 | 86/92% |
| *Ceiling:* Claude Opus 5.5 | 2.3 s | 81/83% | 86/86% | 82/83% | 10/10 | 0 | 7/17/0 | 0/2/38 | 84/84% |

\* **Latency as recorded in these runs includes any rate-limit backoff and malformed-reply retries.** Neither was
counted, so how often a chat model broke its JSON format in these runs is **unknown**, not zero. `run_eis.py` now
times only the successful request and reports backoffs and retries. One re-check so far: Claude Haiku 5.5, model
latency only, p50 2.75 s with 0 backoffs and 0 retries on 18 calls, which matches the recorded 2.8 s.

Gemini 3.1 Pro and GPT-6.2 sol pro were **stopped part-way** (471 and 441 of 576 calls) and are not scored. MA:
reasoning and pro tiers are too slow and costly to be of use unless the work is batch. No local models were run.

**Repeated draws.** Only **25 of 64** rows were sent three different example pairs. For 31 rows, all 6 stored lines
are identical: the OTel message body is constant, and what varies sits in attributes the export doesn't include.
Another 8 rows have too few examples. On those 39 rows, "stable" means stable across *identical* calls, not across
different examples. Of the 10 security rows, 5 had three distinct inputs; the scanner-probe row
(`frontend-proxy:24`) had two. `score.py` lists these rows in `repeated_draw_rows`.

What the eleven runs show (strict):
- **Capability is not the limit.** On flows, the expensive models (GPT-5.4 82%, Opus 81–83%) are no better than the
  fast ones (GPT-5.4 mini 84%, Sonnet 83%, Gemini Flash 83%). Every chat model is at 77–84% at its better style,
  decision models at 77–80%. Six rows are wrong in every run (two with alternatives accepted): `kafka:108`,
  `kafka:17`, `cart:1`, `currency:1` and two review-row dumps. Each is a label or description question.
- **Security has one hard row, tested on only two distinct inputs.** Every model that misses security misses
  `frontend-proxy:24` (internet scanner probes), calling it access, consistently on both inputs. All three decision
  models, Sonnet, Gemini Flash and Opus catch it.
- **Sensitive data is where models differ most.** GPT-6.2 sol is the only model both complete and clean: 24/24 yes,
  no wrong yes on clean rows, 98% stable. Claude models and gpt-oss lean towards unsure on sensitive rows; jina
  leans towards a wrong "no". Many of the sensitive rows are among the 31 whose example lines are all identical.
- **Speed versus quality.** The decision models are 5–30× faster, match chat models on security, and trail the best
  fast chat models by 4–7 points on strict flows.
- **A per-question split looks plausible but is untested:** security from a decision model, sensitive data from a
  fast chat model. Every claim here needs a held-out set and corrected labels first.

## With attributes, 2026-12-19 (production candidates; labels corrected by MA)

**Input.** `fetch_attrs.py` fetched example records for each OTel fingerprint from the last 14 days. Each example
line carries the record's attributes, severity, scope and event name. Resource attributes, the record's own trace and
span IDs, and timestamps are left out. Trace and span IDs that a service writes as attributes (`otelTraceID`,
`otelSpanID`, `otelTraceSampled`; 15 rows) are kept. Fingerprints and labels are unchanged; syslog rows are unchanged. All 50 OTel
fingerprints have attribute examples.

**Corrected after code review (fixture v2).** The first fetch (v1, `-attrs.json`) had two matching bugs:
- **The search phrase was broken for 3 rows.** It was cut mid-word for `product-reviews:14` and `product-reviews:80`,
  and was punctuation only for `load-generator:21`, so the search found nothing. An earlier version of this section
  said those rows "had no records in the window". That was wrong: they match 48, 300 and 101 records.
- **A mask could swallow several words,** so two rows took examples from other templates: `load-generator:37` (70 of
  135 matched records) and `frontend-proxy:24` (17 of 21).

v2 (`-attrs-v2.json`) replaced those 5 rows' examples. Its other rows were judged unchanged by running the old and new
matching on *today's* records. That missed a row whose v1 examples came from a different window: a second review found
2 of `frontend-proxy:22`'s examples fail the template (one token too many), and `product-reviews:14`'s 6 examples could
not be checked at all, because the rendered line cuts the body at 600 chars of a ~1500-char template.

v3 (`-attrs-v3.json`, current) is built by `refetch_rows.py`: it checks **every kept example** against its template
and re-fetches only rows that fail or cannot be checked (those 2). Re-fetched rows store each example's full body
(`example_bodies`), so they stay checkable. All 230 OTel examples in v3 match their template, including under the
stricter matcher added after a third, fresh-context review (a mask is never empty, and only the miner's mask names
count as masks), so no further re-fetch was needed. The models were rerun on
the 2 rows; `*_attrs3_answers` are the v2 answers with those rows replaced (`splice_answers.py`). v1 and v2 and
their answers are kept.

**Fewer examples on 13 rows.** 35 OTel rows have 6 examples; 13 have 1. That is the data, not sampling: paging back
through up to 1,500 matching records finds one distinct body and attribute set for each of them (e.g. `ad:1`,
`currency:1`, with over 100,000 records each). 9 of those rows had 6 body-only examples, so their body → attrs
comparison is not like for like. `product-reviews:14`'s lines show the first 600 of ~1500 chars.

**Diversity.** Rows with three distinct inputs: 43 of 64 (body only: 25). Ignoring values that differ on every
example of a row, 28. That is a lower bound, because the rule strips trace IDs but also user IDs and amounts.

**Labels changed by MA:** `checkout:1` (attribute `user_id`) and `email:1` (attribute `email.recipient`) are now
sensitive. So are `payment:1` (its attributes carry the full card number, CVV and expiry) and `payment:2`
(`cardType`, `lastFourDigits`). That makes 28 sensitive rows and 36 clean ones. Both sides of the table below use
these labels, so body → attrs is the effect of the input alone; earlier sections used the old labels.

Nine production candidates, run with the fixed runner (model latency only; backoffs and retries counted). Expensive
tiers were not rerun. Only gpt-oss-120b broke format: 6 malformed replies in 582 on v1, none on the two reruns. The table is v3.

| Model | Flows strict p/c: body → attrs | Noise/signal p/c | Security | Sensitive rows y/?/n: body → attrs | Clean rows y/?/n: body → attrs | Stable p/c |
|---|---|---|---|---|---|---|
| jina-decision-v1 | 77/77 → **84**/77% | 81/78% | 10/10 | 6/2/20 → 12/2/14 | 0/0/36 → 0/0/36 | 83/84% |
| typesafe-jev-1.14 | 69/80 → 71/80% | 68/78% | 10/10 | 16/12/0 → 18/10/0 | 0/23/13 → 0/25/11 | 77/86% |
| typesafe-jev-1.13 | 70/77 → 73/77% | 70/75% | 10/10 | 14/14/0 → 18/10/0 | 0/19/17 → 0/22/14 | 75/86% |
| Claude Sonnet 5.5 | 83/77 → 85/77% | 85/79% | 10/10 | 6/15/7 → 8/16/4 | 0/1/35 → 0/0/36 | 83/81% |
| gpt-oss-120b | 77/77 → 79/79% | 81/81% | 9/10 | 5/19/4 → 10/14/4 | 0/1/35 → 0/2/34 | 86/89% |
| GPT-6.2 sol | 77/80 → 83/**88**% | 86/88% | 9/10 | 24/0/4 → **28/0/0** | 0/3/33 → 0/2/34 | 92/97% |
| Claude Haiku 5.5 | 80/77 → 81/81% | 81/81% | 9/10 | 15/13/0 → 17/11/0 | 0/3/33 → 0/1/35 | 86/84% |
| GPT-5.4 mini | 84/82 → 85/85% | 85/87% | 9/10 | 24/4/0 → 24/4/0 | 3/9/24 → 0/12/24 | 86/88% |
| Gemini 3.8 Flash | 83/82 → **88**/86% | 88/88% | 10/10 | 24/1/3 → **27/1/0** | 0/1/35 → 0/0/36 | 86/91% |

**On the 7 rows whose sensitive data sits only in attributes** (`checkout:1`, `email:1`, `accounting:1`, `cart:1`,
`cart:2`, `payment:1`, `payment:2`; none of them changed in v2), yes/unsure/no, body → attrs:
- GPT-6.2 sol 3/0/4 → **7/0/0**; Gemini Flash 4/0/3 → **7/0/0**;
- jina 0/0/7 → 5/0/2; Sonnet 2/2/3 → 5/2/0; gpt-oss 0/4/3 → 4/2/1;
- Haiku, GPT-5.4 mini and both typesafe → 6/1/0.

**H3 bars, attrs run.** No model passes. The closest are GPT-6.2 sol (choice: flows 0.881 and security 0.9 fail;
sensitive 1.0, stability 0.969 and groups pass) and Gemini Flash (yes/no: flows 0.878 and stability 0.859 fail;
security, sensitive and groups pass). Flows below the 0.90 bar is the common failure.

What the attributes show:
- **Flows improve for most models,** by up to 8 points strict (GPT-6.2 sol choice 80 → 88%, Gemini Flash 83 → 88%,
  jina yes/no 77 → 84%). Rows wrong in every run fall from 6 to 3 (`cart:1`, `currency:1`, `kafka:17`), and to 0 with
  alternatives accepted. Typesafe gains little.
- **Sensitive data in attributes is now found.** That was rung 4's main gap. GPT-6.2 sol is complete (28/28) and
  Gemini Flash nearly so (27, plus one row where unsure is accepted).
- **No model calls a clean row sensitive** once the payment rows are labelled. Those "false alarms" were label gaps.
- **Security is as on bodies.** GPT-6.2 sol's 10/10 on v1 came from `frontend-proxy:24` examples that belonged to
  other templates; with its own records it misses the scanner probes again (9/10).
- **Stability is 75–97%.** It is now tested on 43 rows with three distinct inputs, not 25, but 21 rows still repeat
  their inputs and are counted in it, so it is still partly inflated.

## Not done

- Chat-model prompts were written once and not tuned; decision-model questions likewise.
- Latency and malformed-reply rates for the committed runs are as recorded (see the * note); re-running with the
  fixed runner would measure them properly.
- Rung 5 (`sensitive_where`, which field holds the data) is still not asked. The attribute names are now in the input.
- **`sensitive_where` and the access-log status field are not scored yet.** Both need candidate locations listed
  per fingerprint; the attribute names are now in the input but not yet listed as candidates.
- **Labels are Claude's draft.** 23 of 64 rows are marked unsure.
- **Review:** `fetch_attrs.py` and this section had three reviews on 2026-12-19: 9 findings, then 6, then 4 more from a
  fresh-context review. A fourth (`/code-review` high over `40ddf8d..2aaadfc`) found 6: paging by `from` on the
  still-ingesting index could return a record twice (inflating `matched`, hiding id-like attributes); a phrase whose
  hits were all other templates ended the search; `--base` relabels never re-fetched a row whose new labelled attribute
  its examples do not show; splice checked counts, not calls; two test gaps. All fixed; each fix was reverted on purpose
  and its test failed at its assertion. A fifth review, of those fixes, found 6 more: the new label check matched names
  exactly, but the labels name attributes loosely (`email.recipient` for `app.email.recipient`, `OrderResult` for
  `@OrderResult`), so a re-fetch would have redone `email:1` and `accounting:1` for nothing (`render()` had the same
  mismatch); a failed PIT close could abort a run or hide the search error; a re-fetch that finds nothing put a
  body-only row into SUBSET (it now keeps its previous examples); stats kept only the last phrase tried; one test gap.
  Fixed and mutation-checked; accepted as is: `shown_keys` parses the rendered line, so a value holding `; name=`
  could fool it. 79 tests pass. On v3 with the real labels, all 7 labelled attributes resolve and nothing needs a
  re-fetch. **The fifth round's fixes have not been reviewed.**
- **Fixtures cannot be re-fetched to the same result.** The search window is `now-14d`. Exercising the fixed fetch on
  11 rows against the lab on 2026-12-19 reproduced v3's example counts for 10; `checkout:8`'s only record ever
  (2026-12-05T23:14Z) has left the window, so a re-fetch now gives it no examples. v3 is the record; keep it.
  The paging bug did not touch v3's examples (they are deduplicated by line), only the printed `signatures`/`idlike`
  stats of rows that paged.
