# Handoff: intent decision layer, spike 003 (H3 decision-model agreement)

**Written by Claude, 2026-12-19, for a new Claude Code session.** Start here, then read the spike README.
The separate GSD handoff (`HANDOFF-gsd-intent-decision-layer-2026-12-19.md`) is for the Gemini CLI only; never run GSD
from Claude Code.

## Update, later on 2026-12-19

Step 1 below is done: `/code-review` high over `40ddf8d..2aaadfc` found 6 (3 important). All are fixed in the spike
003 code, with 7 new tests (75 pass), each mutation-checked; the PIT paging was exercised on 11 rows against the lab.
Those fixes were reviewed in turn (6 more, fixed, 79 tests); **the second round of fixes is not reviewed**. All of it is uncommitted. See the spike README "Not done" for details,
including why fixtures cannot be re-fetched to the same result (`checkout:8` aged out of the 14-day window).

## Where things stand

- **Repo:** `~/Documents/Claude/Projects/LogstashUI-otel`, branch `spike/intent-decision-layer`, last commit
  `2aaadfc`. **Nothing is pushed.** Working tree clean at handoff (this file is new and uncommitted).
- **H3 result:** no model passes. Flow agreement below the 0.90 bar is the bar every model fails. The closest two
  each pass 3 of 5 bars:
  - GPT-6.2 sol (choice): flows 0.881; sensitive 28/28; stability 0.969.
  - Gemini 3.8 Flash (yes/no): flows 0.878; sensitive 27/28.

  Expensive and reasoning tiers were no better, at 77–84% strict on bodies.
- **Main finding:** the model's input must include the record's **attributes**, not just the message body. OTel bodies
  are often constant strings. With attributes, flows reach 88% strict and sensitive data held only in attributes is
  found (7 of 7 rows for the best two models).
- **Code state:** everything in spike 003 has been run (EXERCISED). The fetch code has had three reviews: 9, then 6, then
  4 findings, all fixed, tested and mutation-checked. **The last round (`40ddf8d..2aaadfc`) has not been reviewed.**

## Read these

| Path | What |
|---|---|
| `.planning/spikes/003-decision-model-agreement/README.md` | Spike 003: files, how to run, every model run, the "With attributes" section (current results), "Not done" |
| `docs/intent-decision-layer-status.html` | One-page status sheet (H3 row is current) |
| vault `LogstashUI/intent-decision-layer-cached-model-decisions-design-2026-12-18.md` | Design; review log r3.7–r3.15 at the end holds this session's conclusions |
| vault `LogstashUI/h3-labelled-set-draft-2026-12-19.md` | Labelled set, protocol, pass bars; MA's label changes marked "(MA 2026-12-19)" |
| vault `elastic/eis-decision-models-2026-12-17.md` | EIS decision-model request format |
| memory `project_intent_decision_layer.md` | MA's decisions and the running state |

Vault = `~/Documents/Claude/Claude/`.

## Data (vault only: raw lab log lines never go in the repo)

| File in vault `LogstashUI/` | Role |
|---|---|
| `h3-labelled-set-2026-12-19.json` | The labelled set (64 rows: 50 OTel, 14 syslog). **Labels live here**; MA edits go here |
| `h3-labelled-set-2026-12-19-attrs-v3.json` | **Current** model input: examples with attributes; all 230 OTel examples match their template |
| `-attrs.json` (v1), `-attrs-v2.json` | Earlier versions, kept because committed answers were made from them |
| `h3-attrs-v3-subset.json` | The 2 rows re-fetched for v3 |

Repo `output/` holds answers (fingerprint ids and probabilities only). The current answers are
`*_attrs3_answers_2026-12-19.jsonl` for 9 models; the `*_answers_` files are body-only. Before every commit, grep
the staged diff for example text, `[attributes`, reply text and keys.

## Decided by MA (take as given)

- A Logstash/LogstashUI feature: LogstashUI does the deterministic work, an Elastic-side agent does EIS inference,
  and LogstashAgent relays the released set.
- **Scope:** data-handling decisions at volume (drop, redact, Elastic vs S3, run a processor), not actionable
  decisions. A person defines flows; the model assigns each fingerprint to one; a person-written order resolves
  overlaps; the model never writes actions or parameters.
- **The work is exploratory:** find where the boundary is, not a single pass/fail.
- **Model scope:**
  - Reasoning and pro tiers are not candidates: too slow and costly unless the work is batch.
  - No local models.
- **Labels set by MA:** `checkout:1`, `email:1`, `payment:1` and `payment:2` are sensitive (attribute-held).

## Open for MA

1. 23 of 64 labels are marked unsure, and Claude's draft alternative flows are not approved. "+alt" scores count them;
   strict scores don't.
2. One flow per kind of event, or fan-out?
3. Should the S3 archive hold raw or redacted data?
4. The pass bars (flows 0.90, security 1.00, sensitive 0.95, stability 0.95, groups 1.00).
5. R10: when a template generalizes, re-decide, or put a template version in the cache key? This sets H1's real
   decision volume (spike 001).

## Suggested next steps, in order

1. **`/code-review` the range `40ddf8d..2aaadfc`.** It's the only unreviewed code, and nothing counts as done until
   it's reviewed.
2. **Work on flows, since flows are the bar every model fails.** Rewrite the flow descriptions against a **held-out
   set** (none exists yet) once MA settles the unsure labels. The rows wrong in every run, strict:
   - `cart:1`
   - `currency:1`
   - `kafka:17`
3. **Rung 5, `sensitive_where`.** It needs candidate field locations listed per fingerprint. Attribute names are now in
   the input, but it hasn't been asked or scored.
4. **Name the stability caveat.** 13 OTel rows have a single example because their records are identical, so stability
   says nothing on them. 21 rows repeat their inputs.
5. **Spike 001:** the R10 counting fix in `replay_real_order.py` is still not reviewed.

## How to run

```
cd .planning/spikes/003-decision-model-agreement
uv run -q --project ../../.. python -B -m pytest -q -c /dev/null -p no:cacheprovider test_fetch_attrs.py test_score.py test_run_eis.py test_compare.py
```
- **Tests:** 68 pass. `-c /dev/null` keeps the repo's Django pytest settings out. With
  `H3_FIXTURE=<vault>/…-attrs-v3.json`, `test_score.py test_compare.py` pass 37.
- **Score:** `python score.py <fixture> <answers> --mode predicate|choice`. Exit 1 = H3 FAIL.
- **Compare:** `python compare.py <fixture> name=answers.jsonl … [--rows]`.
- **Run a model:** `python run_eis.py <fixture> <out.jsonl> --endpoint <id>`.
  - Decision endpoints are `.jina-decision-v1_decision` and `.typesafe-jev-1.1{3,4}_decision`.
  - Chat endpoints look like `.anthropic-claude-5.5-sonnet-completion`, `.google-gemini-3.8-flash-completion`,
    `.openai-gpt-6.2-sol-completion`, `.openai-gpt-5.4-mini-completion`, `.openai-gpt-oss-120b-completion`.
  - The EIS key is read by `../001-fingerprint-cardinality/lab_export/es.py` from RCA's config. Never print it.
- **New fixture version:**
  - `python refetch_rows.py <in> <out> <subset> --base <labelled set> [--dry-run]` re-fetches only rows whose examples
    fail the template check or can't be checked. It never overwrites a file.
  - Then run the models on the subset, and `python splice_answers.py <old> <new> <out>`.
  - Searches are read-only, against `logs-generic.otel-*` on the lab cluster.

## Gotchas found this session

- **Shell:** zsh doesn't split `$VAR` into words. For loops over model lists, use `bash -c '…'`.
- **Template matching:**
  - A mask is one non-empty token piece: `\S+?`, never `.*?`.
  - A search phrase must be built from whole literal tokens. Cutting mid-word, using punctuation only, or using a
    piece of a masked token all find nothing, and that silently looked like "no records".
- **Checking a derived fixture:** check it against its own invariant (every example matches its template), not against
  a later re-run of the code that produced it. That mistake let v2 keep 2 examples from another template.
- **Mutation checks:** confirm the mutated test fails *at its assertion*. Twice this session, a mutation "failed" because
  of a broken harness or a fixture error, not the assertion.
- **Chat models:** their probabilities are self-reported. gpt-oss-120b sometimes breaks its JSON (about 1%); the
  runner retries and counts it.
