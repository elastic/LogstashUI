# Handoff to GSD (Gemini CLI): intent decision layer — design and planning review

**Written by Claude, 2026-12-19, for MA to run in the Gemini CLI.** GSD is not run from Claude Code.

## Goal

An **independent** read of the design and the evidence so far. Surface options, issues and gaps that the
Claude-side work may have missed, and propose a phase plan. Don't treat Claude's conclusions as settled; challenge
them.

## Read these (absolute paths)

| Doc | What it is |
|---|---|
| `~/Documents/Claude/Claude/LogstashUI/intent-decision-layer-cached-model-decisions-design-2026-12-18.md` | The design (r3.6). Review log at the end; r3.5 and r3.6 hold the latest scope and MA's rationale |
| `~/Documents/Claude/Claude/LogstashUI/h3-labelled-set-draft-2026-12-19.md` | H3 draft: stand-in flows, 64 labelled fingerprints, protocol, pass bars |
| `~/Documents/Claude/Claude/elastic/eis-decision-models-2026-12-17.md` | EIS decision models, and the request format probed 2026-12-19 |
| `.planning/spikes/MANIFEST.md` and `.planning/spikes/00{1,2,3}-*/README.md` | Spike evidence: H1 replay, H2 in Logstash, H3 scorer |
| `docs/intent-decision-layer-status.html` | One-page status sheet |

## Decided (MA). Take these as given

- A Logstash/LogstashUI feature. LogstashUI does the deterministic work, an agent on Elastic does EIS inference,
  and LogstashAgent relays the released set.
- **Scope:** data-handling decisions at volume (observability and security routing): drop, redact, Elasticsearch vs
  S3, run a processor. **Not** actionable decisions.
- A person defines **flows** (processing paths), each with a description of the data it is for. The model assigns
  each kind of event (fingerprint) to a flow. A person-written order resolves overlaps. Value conditions are
  person-written; the model never writes actions or parameters.
- **Rationale:** hand-written filters need the data's shape in advance and a definition per input. At scale (many
  producers, microservices, vibe coding, many senders) they leak or break. A model per event is too slow and costly
  for monitoring and security data. A decision model plus a cache decides once per kind of event, and the criteria
  are the same for any input.

## Open. Where GSD's input is wanted

1. One flow per kind of event, or fan-out to several?
2. Should the S3 archive keep raw data (makes a wrong drop recoverable) or be redacted (sensitive data in only one
   place)?
3. **R10:** when a template generalizes, does the cached decision need re-deciding (a version in the key, or a
   re-decision on every widening)? The code review of 2026-12-19 found that the current R10 count may overstate this.
4. Sensitive data that sits in attributes, or literally in template text, which ships in every release.
5. Many fingerprints per kind of event (product-reviews has 89): group them centrally by meaning, or accept the
   decision volume?
6. Adversarial log text: crafted lines that match a drop flow, or that flood new templates.
7. Phasing: what must be true before a first customer pilot, and what can wait.

## Suggested run (MA, in the Gemini CLI, from the repo root)

```
/gsd:ingest-docs   # point it at the docs above; bootstraps .planning/ (PROJECT, REQUIREMENTS, ROADMAP)
/gsd:discuss-phase 1
```
Lighter alternative, which writes no project structure: `/gsd:explore` with this file as the prompt.

## Bring back

The generated `.planning/` files, or the discussion output. Claude will review them against the evidence. Per MA's
workflow, GSD output is a first pass to react to.
