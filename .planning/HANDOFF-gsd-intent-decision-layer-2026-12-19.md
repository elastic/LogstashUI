# Handoff to GSD (Gemini CLI): intent decision layer, fresh planning start

**Written by Claude for MA to run in the Gemini CLI; rewritten 2026-12-19 22:40.** GSD is not run from Claude Code.
This replaces the 14:29 version.

## Goal

A **fresh, independent** planning pass on **gemini-4-carbon**. Read the design and the evidence. Surface options,
issues and gaps the Claude-side work may have missed. Then propose phases. Don't treat Claude's conclusions as
settled; challenge them.

## Earlier GSD output is not an input

The only earlier GSD run on this, `/gsd:spike H1+H2` on 12-18, ran on gemini-3.8-flash because no model was set. It
built spikes 001/002 on public loghub 2k samples and committed both as VALIDATED (`58e8be0`, `0657ea8`). Real-data
work replaced both verdicts. So:

- `.planning/spikes/CONVENTIONS.md` and the "as simulated" parts of the 001/002 READMEs are **reference only**.
  The same goes for `simulate.py`, `server.py` and `benchmark.py`. Look at them if useful; don't plan from them.
- The evidence is the real-order replay (001), the Logstash measurement (002) and spike 003.

## Read these

They are listed in `.planning/ingest/manifest.yaml`. Two of them are local snapshots of vault notes, because
ingest-docs only reads files inside the repo. The snapshots are git-excluded and the vault copies stay live.

| Doc | What it is |
|---|---|
| this file (ADR, precedence 0) | MA's decisions and the open questions; wins over the design doc's text |
| `.planning/ingest/design-snapshot-2026-12-19.md` (SPEC) | The design, r3.15. The review log at the end (r3.7–r3.15) holds the latest conclusions |
| `.planning/spikes/003-decision-model-agreement/README.md` | H3: every model run, the "With attributes" results, pass bars, "Not done" |
| `.planning/spikes/001-…/README.md`, `002-…/README.md` | H1 and H2 evidence |
| `.planning/ingest/eis-decision-models-snapshot-2026-12-19.md` | EIS decision-model request format |
| `docs/intent-decision-layer-status.html` | One-page status sheet (not in the manifest: HTML) |

## Where the evidence stands (2026-12-19)

- **H1 (cache works):** passes on lab app logs per service. Syslog passes, but fails once template generalizations
  count as decisions (R10). Fails on OS/MDM relay sources (onboarding bursts).
- **H2 (matching cost):** no loss for input-bound pipelines; about 8.5 µs of worker cost per event. A release must
  ship the drain3 routing tree.
- **H3 (model decides well):** no model passes. Flows below the 0.90 bar is the bar every model fails:
  - closest are GPT-6.2 sol at 0.881 and Gemini 3.8 Flash at 0.878, each passing 3 of 5 bars;
  - expensive tiers did no better.

  Main finding: the model's input must include the record's **attributes**, not just the message body. Three rows
  are wrong in every run: `cart:1`, `currency:1`, `kafka:17`.
- **H4, H5:** not run.
- **Limits of the evidence:**
  - Lab data only, no customer logs.
  - Labels are partly Claude's draft: 23 of 64 are marked unsure.
  - 13 rows have one example, so they test no stability.
  - Fixtures can't be re-fetched to the same result (14-day window).

## Decided (MA). Take these as given

- A Logstash/LogstashUI feature. LogstashUI does the deterministic work, an agent on Elastic does EIS inference,
  and LogstashAgent relays the released set. Nothing on the event path calls out.
- **Scope:** data-handling decisions at volume (observability and security routing): drop, redact, Elasticsearch vs
  S3, run a processor. **Not** actionable decisions.
- A person defines **flows** (processing paths), each with a description of the data it is for. The model assigns
  each kind of event (fingerprint) to a flow. A person-written order resolves overlaps. Value conditions are
  person-written; the model never writes actions or parameters.
- **The work is exploratory:** find where the boundary is (which layers hold), not one pass/fail. A no-model floor
  exists: fingerprint cache plus flows a person assigns in LogstashUI.
- **Model scope:**
  - Reasoning and pro tiers are not candidates (too slow and costly unless the work is batch).
  - No local models.
- **Labels set by MA:** `checkout:1`, `email:1`, `payment:1`, `payment:2` are sensitive (attribute-held).
- **Rationale:** hand-written filters need the data's shape in advance and a definition per input. At scale (many
  producers, microservices, vibe coding, many senders) they leak or break. A model per event is too slow and costly
  for monitoring and security data. A decision model plus a cache decides once per kind of event, and the criteria
  are the same for any input.

## Open. Where GSD's input is wanted

1. One flow per kind of event, or fan-out to several?
2. Should the S3 archive keep raw data (makes a wrong drop recoverable) or be redacted (sensitive data in only one
   place)?
3. **R10:** when a template generalizes, does the cached decision need re-deciding (a version in the key, or a
   re-decision on every widening)? This sets H1's real decision volume. The current R10 count may overstate it, and
   its counting fix is not reviewed.
4. Flows fail at 0.88 vs 0.90. Is the gap the labels, the flow descriptions, the input, or the bar? A held-out set
   does not exist yet.
5. Sensitive data that sits in attributes, or literally in template text, which ships in every release.
6. Many fingerprints per kind of event (product-reviews has 89): group them centrally by meaning, or accept the
   decision volume?
7. Adversarial log text: crafted lines that match a drop flow, or that flood new templates.
8. Phasing: what must be true before a first customer pilot, and what can wait (H4/H5, customer logs, OS/MDM sources).

## Run it (MA, from the repo root)

```
cd ~/Documents/Claude/Projects/LogstashUI-otel
gemini -m gemini-4-carbon
/gsd:ingest-docs --mode new --manifest .planning/ingest/manifest.yaml
/gsd:discuss-phase 1
```

- **`--mode new` is required.** `.planning/` already exists, so the default is merge. It will ask you to confirm. Only
  `spikes/`, the handoffs, `config.json` and `ingest/` are there, so no PROJECT/ROADMAP/STATE file gets overwritten.
- **Model (vault `gsd-model-table.md`):** `new-project`/roadmap and `discuss-phase` on open questions go to carbon.
  For `plan-phase` later, use a **new** session on `gemini-4-neon`. Never start `plan-phase` on hydrogen: the
  plan-checker is pinned there.
- **Check the served model** after the first reply. The name you ask for is not proof:
  `grep -o '"model":"[^"]*"' ~/.gemini/tmp/logstashui-otel/chats/session-*.jsonl | sort | uniq -c`
  (newest session). Anything other than carbon under the main role means stop.
- `.planning/config.json` now has the two keys (`model_profile: inherit`, `resolve_model_ids: omit`) that make the
  resolver inherit the session model instead of falling back to opus/balanced. **Not yet known:** whether it also
  applies `~/.gsd/defaults.json`'s workflow switches (research, plan_check and verifier off).

## Bring back

The generated `.planning/` files (PROJECT, REQUIREMENTS, ROADMAP, INGEST-CONFLICTS, the phase-1 CONTEXT) and which
model served them. Claude will review them against the evidence. Per MA's workflow, GSD output is a first pass to
react to.
