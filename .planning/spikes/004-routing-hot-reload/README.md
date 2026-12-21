---
spike: "004"
name: routing-hot-reload
type: comparison
validates: "H4: a fixed action tail enforces flows as data (D-17), and a release swaps in under load without stalling workers, skewing templates against decisions, or keeping revoked rows (D-07)"
verdict: "VALIDATED for the snapshot arm (D-07 shape); translate FAILS live-within-1s and only works with refresh_behaviour replace"
related: [002-template-matching-throughput]
tags: [intent-layer, routing, translate, hot-reload, h4]
---

# Spike 004: routing inside Logstash, flows as data (H4)

**Validates:** design §8 H4 and phase 1's D-07 / D-17 (`.planning/phases/01-*/01-CONTEXT.md`).
MA decided D-17 on 2026-12-20: a flow is a row in the release, and a fixed action tail plus a closed set of sinks
carry it out from `@metadata`. This spike measures whether that holds inside Logstash 9.5.2, and compares two ways
to reload the release:
- **translate arm:** spike 002's matcher, which loads templates in `register()` only, plus
  `translate { refresh_behaviour => "replace" refresh_interval => 1 }`, plus a holding fallback;
- **snapshot arm:** `logstash/snapshot_route.rb`, one immutable snapshot of the whole release (tree, templates,
  masks, decisions) held in a `java.util.concurrent.atomic.AtomicReference`. A loader thread builds the next
  snapshot off to the side and publishes it with one `set()`.

## Method

**Data.** Spike 002's frozen release has 431 drain3 templates, the routing tree and masks. It comes with 204k
held-out reference events and their drain3 oracle (200k real OTel lab events plus 4k synthetic misses and non-ASCII
lines), and spike 002's 2M-event bench slice. `run_h4.py prep` adds an `n` and a synthetic `attributes`
(`user.email`, `card`) to each event, so redaction can be checked. The data is private and lives outside the repo.

**Releases** (`release.py`): release `s` gives base template `b` the flow `FLOWS[(b+s) % 7]` and revokes it when
`(b+s) % 13 == 0`, so every swap visibly moves every fingerprint. In the snapshot arm, even releases renumber every
template id by +100000 in templates, tree and decisions together. A template from one release paired with a decision
from another then becomes a miss, not a silent misroute. Padding rows (`pad-<i>`) bring the table to 10k, 50k or
100k rows. Rows are denormalized flow rows, and both arms read the same `decisions.json`.

**Flows (the closed vocabulary):** `ops` (ES), `access` (ES + archive, composite), `cold` (archive only),
`restricted` (ES, redact `[attributes][user][email]`), `debug` (ES, sample 100‰ by crc32 of the message), `noise`
(drop), `shadow_drop` (drop in shadow: records `would_apply` and does nothing), and `holding` on a miss or
revocation. The tail is one conditional block plus `logstash/actions.rb`. Sinks are `file` outputs (correctness)
or `null` outputs (stall), with the ES index and archive prefix taken from the row.

**Modes** (`run_h4.py`, podman, `--cpus 8`, 2 GB heap, Apple M4):
| Mode | Events | Workers | Swaps | Checks |
|---|---|---|---|---|
| correctness | 204k reference | 1, ordered | none | one named check per action: lookup, routing, drop, sample, redact, shadow |
| consistency | 1.02M (reference ×5) | 8 | every 1 s | consistency (fp + row = the stamped release), staleness (stamped release live then; replaced ≤ 1 s + 0.2 s earlier), monotonic (never older than a release the node already applied, 250 ms batch slack), complete (every event once) |
| stall | 4M (bench ×2) | 8 | every 3 s, or none | lookup-step latency per second, around swaps vs steady; swap → first event on the new release |

**Stall probe** (`probe_start.rb` / `probe_end.rb`): these stamp `System.nanoTime` around the lookup step. Logstash
runs each filter over the whole batch (125 events) before the next filter. So the figure is the lookup step's
latency for an event's batch, and a worker blocked on a reload adds its whole wait to it. The swap is done inside
the container (`ln -sfn` + `mv -T`), and its time is taken from the container clock, the same clock the probe uses.

## Results (2026-12-20, every figure re-derived from `output/*.json`)

**Verdict.**
- **The snapshot arm passes every H4 check.** It routes all eight actions correctly from data. Swapping a 100k-row
  release adds no worker stall above the no-swap control's noise. Every release was live within 0.62 s. No event
  mixed releases, and none was lost.
- **The translate arm routes correctly but fails "live within 1 s".** Old rows were still applied up to 2.0 s after a
  swap. Its reload stall grows with table size: about 0.5 s at 100k rows. It also skips releases that arrive faster
  than its timer. With the default `merge` reload, a revoked row stays in force.
- **This backs D-07:** one snapshot, built off to the side and swapped with one pointer write.

### Correctness: flows as data, every action (204k events, 1 worker, ordered)
| Check | Events checked | snapshot | translate |
|---|---|---|---|
| lookup (fingerprint, flow, seq = oracle) | 144,887 delivered | PASS | PASS |
| routing (ES only, ES + archive, archive only, holding) | 64,166 | PASS | PASS |
| drop (absent from every sink) | 16,057 | PASS | PASS |
| sample (exact crc32 prediction, 100‰) | 55,000 | PASS | PASS |
| redact (`user.email` gone, `card` kept; nothing else redacted) | 52,788 | PASS | PASS |
| shadow (delivered unchanged, tagged `would_apply`) | 15,989 | PASS | PASS |

The fixed tail (one conditional block plus `actions.rb`) carried out all of it from row data. Adding a flow means
adding rows, not pipeline code (D-17).

### Reload under load: stall (4M events, 8 workers, swap every 3 s)
"Stall" is the largest lookup-step latency per batch of 125 in the 3 s after each swap. The control row is the
same pipeline at 100k rows with no swaps.
| Arm | Rows | Events/s | Stall per swap (max) | Swap → first event on the new release |
|---|---|---|---|---|
| translate | control, no swaps | 164,691 | 47 ms max any second | — |
| translate | 10k | 151,919 | 29–66 ms | 43–1,872 ms |
| translate | 50k | 150,627 | 150–186 ms (last swap 5 ms) | 423–2,121 ms |
| translate | 100k | 145,679 | **309–497 ms** (last swap 5 ms) | 810–2,259 ms |
| snapshot | control, no swaps | 166,079 | 23 ms max any second | — |
| snapshot | 10k | 169,131 | 5–32 ms | 28–369 ms |
| snapshot | 50k | 168,354 | 16–28 ms | 127–522 ms |
| snapshot | 100k | 160,673 | 20–35 ms | 182–616 ms |

- **translate's stall grows with table size**, at about 3–5 µs per row. The parse runs under the write lock (read
  from source on 2026-12-20). Extrapolating, which was not measured, it reaches 1 s at roughly 200–300k rows.
  Swaps every 3 s cost it 8–12% of throughput compared with its control.
- **The snapshot arm's swap max is 20–35 ms at every size, against a 23 ms control.** Its p99 is ≤ 4.1 ms both with
  and without swaps. D-07's "0 ms stall" is too strong: the 100k max is about 12 ms above the control, most likely
  GC from the parse on the loader thread. No worker waits on a lock.
- **The lookup step costs** 9.4 µs per event in the snapshot arm (mask, match and lookup in one filter). The
  translate arm costs 16.6 µs: match 10.5, translate 3.9 (including `deep_clone` of the row) and fallback 2.1.
  Neither arm swapped during these figures.
- The last swap in each translate run (5 ms) came as the input ran out, so there was little to block.

### Reload under load: consistency (1.02M events, 8 workers, swap every 1 s)
In the snapshot arm, even releases renumber every template id, so a template from one release and a decision from
another would show up as an error.
| Arm | Rows | consistency (no skew) | staleness (≤ 1 s + 0.2 s) | monotonic | complete | Worst stale | Releases skipped |
|---|---|---|---|---|---|---|---|
| snapshot | 10k | PASS | PASS | PASS | PASS | 540 ms | 0 of 8 |
| snapshot | 100k | PASS | PASS | PASS | PASS | 465 ms | 0 of 8 |
| translate | 10k | PASS | **FAIL** (111,250 events) | PASS | PASS | 1,919 ms | 3 of 9 |
| translate | 100k | PASS | **FAIL** (391,447 events) | PASS | PASS | 2,003 ms | 4 of 9 |

- translate's timer runs every 1 s and its reload then has to parse the file. So a release takes 1–2 s to apply,
  and one replaced within a second is never applied at all ("skipped": the node goes straight to the next one).
  Skipping is harmless, since the newest release wins. The lag is the failure.
- translate's templates load in `register()` only (spike 002's matcher). It **cannot ship a template change without
  a pipeline restart**. That is why its consistency run keeps template ids fixed, and why the snapshot arm is the
  only one that renumbers.

### Proof each check can fail (one mutant at a time; each goes red at its own check and only there)
| Mutant | Run | Red at | Failures | Every other check |
|---|---|---|---|---|
| translate `refresh_behaviour => "merge"` (the default) | consistency, 10k | **monotonic** | 38,739 events used release k-1 after the node had applied k: revoked rows never removed | consistency, complete PASS. Staleness also red, as it is for translate without the mutant |
| snapshot refilled in place (clear, then refill the live tables) | consistency, 100k | **consistency** | 1,054 events got holding from a half-built release | staleness, monotonic, complete PASS |
| shadow guard removed from the tail | correctness | **shadow** | 15,989 (all shadow events dropped) | 5 others PASS |
| oracle: `ops` index changed in the checker only | correctness | **routing** | 12,212 (all `ops` events) | 5 others PASS |
| `sleep 0.5` on the worker path at each new release | stall, 10k | **stall probe** | 501–508 ms on all 7 swaps | — |

The checker's own new assertions (staleness lag, monotonic, complete) are also checked offline by
`test_checks.py BASE_DIR`. It runs 6 hand-built cases (clean, 1.5 s stale, 0.9 s late but allowed, regressed, lost,
duplicate), and each goes red only at its own check.

## Code review (2026-12-20, `/code-review` high over the spike's files)
Six findings: 3 fixed, 3 accepted in writing.
- **Fixed:** staleness grace was 3 s, wider than the 1 s target; it is now 1 s + 0.2 s, with each late event's lag
  reported. No completeness check: added. Swap → live nulls didn't say whether a release was skipped or saw no
  traffic: they are now labelled.
- **Accepted: "steady" in swap runs covers only 1–5 s.** This write-up compares against the no-swap control runs
  instead, and the stall table above does that.
- **Accepted: the lookup check skips dropped and sampled-out events.** Their fingerprints come from the same
  matcher that is checked on 144,887 delivered events, and spike 002 proved that matcher 200k/200k against drain3.
- **Accepted for the spike: a broken release is retried and logged every 500 ms.** Production needs a once-only log,
  plus the applied seq reported through LogstashAgent's check-in (D-08).

## What this does not show
- **Sinks are `file`/`null`, not ES or S3**, so a stalled sink blocking all flows (D-17's trade-off) is not
  measured.
- **The snapshot filter is a ruby filter, and its threads have no close hook.** A pipeline reload leaks this spike's
  loader thread. "Poller guard" below fixes that. A Java plugin's cost may differ from 9.4 µs.
- **Sampling hashes the message text only**, so identical messages are all kept or all dropped, and an empty message is
  always kept. Phase 1 must hash an event identity instead.
- **Padding rows are synthetic keys.** They test table size and parse cost, not real fingerprint variety. Real
  fingerprints here are the template id only: no source identity or field-set hash (D-03). Value conditions (D-13)
  are not exercised.
- **One machine** (Apple M4, podman, 8 CPUs, 2 GB heap), and 1–3 s swap spacing is far faster than real release
  cadence. The 100k stall figure doesn't depend on cadence; the skipped releases do.

## Poller guard (2026-12-20, after the main run)
A filter script has no close hook, so each pipeline reload starts another loader thread. Fix: `register` puts a stop
flag in a process-wide `ConcurrentHashMap` (a Ruby global) keyed by pipeline id, and sets the flag it replaced. Tested in
Logstash 9.5.2 with `config.reload.automatic`, 5 pipeline reloads each, counting pollers by heartbeat
(`logstash/poller_guard.rb`):

| Arm | Registers | Pollers still running |
|---|---|---|
| guarded | 6 | **1** |
| unguarded (control) | 6 | **6** |

- The guarded pipeline received no events at all and still picked up a symlink swap within one 250 ms poll. A check
  placed inside `filter` could not do that.
- Trap: `script_params => { "guard" => false }` arrives in Ruby as the string `"false"`, which is truthy. It silently
  turned the first control run into a second guarded one.
- One run per arm. Deleting a pipeline outright leaves its one poller running until Logstash restarts.

## Files
- `release.py`: flows, releases, padding, and the oracle (`expected`, `keep_after_sample`).
- `run_h4.py`: pipeline generation, podman runs, in-container swaps, every check, and the mutants.
- `test_checks.py`: offline mutation cases for the consistency checker.
- `logstash/`: `snapshot_route.rb`, `fallback.rb`, `actions.rb`, `probe_start.rb`, `probe_end.rb`, `stamp.rb`.
  The translate arm reuses `002…/logstash/template_match.rb` unchanged.
- `output/`: results JSON. Counts, timings and event numbers only; no message text.
