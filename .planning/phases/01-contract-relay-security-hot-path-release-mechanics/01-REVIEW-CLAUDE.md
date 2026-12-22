# Phase 1 review by Claude, 2026-12-21

Reviewed at LogstashUI-otel `d2dc2d3` and LogstashAgent-decision-layer `3c76959` (`feat/decision-release-relay`).
Three independent reviewers read the diffs (hot path, release relay, core engine). Claude reran the key probes and every
test suite.

**State of phase 1: EXERCISED, not PROVEN, not REVIEWED-clean.** Every suite passes (below), but the findings show
places where the tests cannot fail. `01-VERIFICATION.md` says "passed", but:
- the GSD verifier hit Gemini's 10-minute agent time limit before writing it;
- the orchestrator then wrote the report from the verifier's notes;
- the 12 Logstash tests were not rerun after commits `fc1e48a` and `f60848d`.

Each finding needs a resolution: fixed (with a test that goes red without the fix) or accepted in writing.

## Test rerun, 2026-12-21 19:06-19:16, by Claude

| Suite | Result |
|---|---|
| Fast Python (core, compiler, drain3 parity, publish, agent API, corpus replay) | 101 passed |
| LogstashAgent full suite | 1,190 passed |
| Live port-9500 end-to-end | 1 passed (61 s) |
| Logstash 9.5.2 hot path and render (ES, S3) | 12 passed (412 s) |

My benchmark run: no-filter 164,493 eps, filtered 168,919 eps (loss **-2.69%**), whole filter 41.4 µs per event,
match-and-lookup slice 9.32 µs, slowest swap 786 ms, 0 lost, 0 skew.

## Critical

| # | Where | Problem | Evidence |
|---|---|---|---|
| C1 | agent `decision_bundle.py:938-983, 1160` | After a release fails, the next release is reverted right away. The `failed` status file is stale and still names the old target. The agent removes `current`, but the watermark has already moved to the new seq, so that release is refused for good. **One bad release leaves the node in `no_release` until someone fixes it by hand.** It also happens when N+1 arrives before the poller rewrites the status file. | CONFIRMED: Claude reran `scratchpad/review-b/stale_failed.py first_fail` and got `BundleReplayError: release_seq 2 <= highest accepted 2` |

## Important

| # | Where | Problem | Evidence |
|---|---|---|---|
| I1 | agent `decision_bundle.py:228, 966-1009` | The status dir is `0o777` with no sticky bit, and the watermark is raised to whatever `failed_seq`/`live_seq` a status file holds. With `failed_seq: 2^63-1`, every future release is refused. With `"abc"`, every reconcile and sync raises `ValueError`. Any local user can force a revert or a false `live`. | CONFIRMED by run |
| I2 | `pipeline_render.py:343-356` | A shadow row skips `actions.rb` entirely, so its `redact` paths and `[event][original]` are never removed. A shadow row with `redact` plus ES or normal-archive outputs therefore delivers the secret. | CONFIRMED by reading |
| I3 | `actions.rb:27-38` | Redaction misses keys with a literal dot nested inside an object, e.g. `{"attributes":{"user.email":...}}`, which is the normal OTel attribute shape. The AST resolver does find that form, so a field can be matched on but not redacted. | CONFIRMED by reading |
| I4 | `scrubber.py:30-186` | The scrubber does not catch a full three-part JWT (the `$` anchor is wrong), `pwd=hunter2`, `x-api-key=...`, `host=10.0.0.5`, bracketed IPv6, or digit-free random secrets. The "0 PII remaining" figure in `01-CORPUS-REPLAY.md` re-runs the same classifier on its own output, so it is 0 by construction. | CONFIRMED: Claude reran the probes, which returned `None` for the JWT, `pwd=hunter2`, `host=10.0.0.5` and a 32-character digit-free secret |
| I5 | `conformance.py:240-370`, `snapshot_route.rb:453-471` | The in-Logstash activation check never tests a binding or a condition. All 316 vectors expect `holding`, and 0 evaluate an AST node, because they use a synthetic service that no bound fingerprint has. It checks only `flow`, never `out`/`redact`/`drop`/`sample_permille`/`shadow`. A broken `gte` or `resolve_winning_flow` would still go live. | CONFIRMED: Claude reran `astcov.py`: `{'holding': 316}`, 0 AST |
| I6 | `ast_eval.py:56-124` | `neq` returns True on a type mismatch (spec: false). `{"op":"any","args":[null]}` passes validation and evaluates True. There is no depth cap. A destructive flow with `neq` can fire on the wrong events. | CONFIRMED for `neq` by Claude's rerun. The reviewer's "`not` on a missing field returns True" did **not** reproduce (False). |
| I7 | agent `controller.py:1874, 2218, 2668` | When every pipeline in an update is deferred, `update_pipelines` returns False. Callers treat that as a failure: a runtime upgrade in progress is rolled back, a keystore change gets no restart, and in the legacy path the rollout aborts. | traced |
| I8 | `release_store.py:308-354` | The seq is claimed before signing, writing and the row insert. If anything fails after that, every check-in targets a release that does not exist (agent gets 404), and the last good release is never delivered until another publish succeeds. | traced |
| I9 | `snapshot_route.rb:1057-1074` | `[@metadata][d]` is set to holding before the event identity is computed. If `JSON.generate` raises (NaN/Infinity, invalid UTF-8), `holding_doc_id` stays unset. The output then uses the literal `%{...}` string as one shared id, and every such event after the first is lost on `create`. The same ordering lets sampling fall back to `message`, which the spec forbids. | PLAUSIBLE: MRI behavior shown, not yet run in JRuby |
| I10 | `widening.py:99-121` | Auto-carry ignores `redact` and `archive_payload_mode`, and ignores the flows of the sibling templates a widened template now absorbs. A keep template and a drop template can merge with no risk reason raised. | PLAUSIBLE (traced) |
| I11 | `snapshot_route.rb:1037-1049` | Events that carry a position hash the whole event, `@timestamp` included, so a redelivered Kafka offset gets a new id and is duplicated in holding. The test passes only because it supplies `@timestamp`. The Logstash `file` input may not emit `log.offset` at all, so file events would always be treated as having no position. | PLAUSIBLE |
| I12 | `pipeline_render.py:53-58` | LSCL escaping does not handle a value ending in `\`, so registry values (region, bucket, endpoint) could inject config. Reject `\` and `"` instead of escaping them. | PLAUSIBLE: not run through Logstash's parser |

## Measurement findings (gates that pass but measure less than they claim)

| # | Finding |
|---|---|
| M1 | **The 10% throughput gate can't detect a slowdown below about 1.2x.** Three runs gave +0.65%, -8.63% and -2.69%. Each run is a single sample, and the control runs first on a cold file cache. The setup is input-bound with about 5-19% worker headroom, so the gate goes red only when the filter is about 1.2-1.3x slower than now (a 2x slowdown would go red). It says nothing about a CPU-bound pipeline. There, staying under 10% needs the rest of the pipeline to cost at least about 370-390 µs per event. **MA to decide:** what filter cost per event is acceptable, and which pipelines to measure it on. |
| M2 | The 10.7 µs gate moved its boundary. Spike 004's 9.4 µs covered the whole plugin: field get, whitespace folding, masks, lookup and sets. The new 9.3-9.7 µs "match-and-lookup" slice leaves out normalization and field get/set. Compared like for like it is about 15.4 µs, above 10.7. The executor's first cut with normalization included measured 14.2 µs and failed. |
| M3 | The whole filter costs 41-43 µs per event, about 4.5x the spike. About 25 µs of that is reading the schema profile and hashing the field set, and no gate covers it. The benchmark has no conditions, redaction, sampling or drop, so `ast_us` and `actions.rb` cost are effectively no-ops. `breakeven_pipeline_cost_us` is hard-coded to 0.0. |
| M4 | A raw vault adds 24 µs per event (01-02 summary, not re-derived). |

## Minor

- Rollback re-signs whatever archive bytes are on disk, without checking the stored SHA-256. Anyone who can write `DATA_DIR/decision_releases` gets their Ruby signed and pushed fleet-wide. `release_store.py:389-422`
- `pin_signing_key_from_enrollment` runs about 9 non-atomic state writes outside the bundle lock, so it can race an in-flight sync. agent `enrollment.py:345`
- A check-in with no fingerprint clears `decision_signing_key_mismatch`, so a mismatched agent shows as healthy. `agent_api.py:258-262`
- Releases are global: any enrolled agent can download every release, and every agent is poked. This matches "compile once" but is not written down as a decision.
- `tarfile.getmembers()` decompresses the whole archive before the size and signature checks.
- Gaps in Python/JRuby parity that the vectors never probe:
  - duplicate field paths (`a.b` both as a literal key and nested);
  - a trailing NUL is stripped differently;
  - floats and lists are formatted differently;
  - Ruby checks custom profiles and Python does not;
  - the `mask_required_char` heuristic.
- After a reload, the old poller can overwrite the new instance's status. Both instances share one stage-stats tmp path, and `$dl_stage_reporters` is dead code.
- `ensure_outside_git_worktree` uses `abspath`, not `realpath`, so a symlink into the repo passes.
- The corpus privacy test uses a 6-string denylist, so message text committed to the summary JSON would pass. It should check against an allowlist of keys and types.
- `redact="email"` becomes `['e','m','a','i','l']`, and the compiled row drops `trust_tier`/`human_approval_id`.
- The corpus replay zeroes attribute values, so `when` clauses on attribute values are never exercised. Say so in `01-CORPUS-REPLAY.md`.

## Checked and clean

- Only the Ed25519 **public** key leaves LogstashUI. It is sent in plain text at enrollment, or wrapped with the agent's key at check-in. The private key stays encrypted in `DecisionReleaseState`.
- Port 9500 can't pin or replace a key, and the poke route is authenticated.
- The bundle is verified and installed from the same in-memory bytes, with no gap for a swap. Traversal, symlink, hardlink and device members are rejected.
- The source identity and the field-set hash are canonical.
- The committed corpus summary holds counts and service names only.
- The raw exports (1.8 GB) are in `~/.local/share/logstashui-decision-layer`, mode 700.

## Process notes

- Gemini stopped 9 of 13 agent runs at a turn or time limit. The `gsd-executor` override (100 turns, 60 min) worked. `gsd-verifier` has no override and hit the 10-minute limit.
- Side effect of this review: importing `logstashagent.main` rewrote the agent worktree's gitignored dev file `src/logstashagent/data/state.json`. It loaded the existing agent id, so nothing was lost.

## Resolutions, 2026-12-21 (uncommitted)

"Proven" means the new test fails without the fix: either on the original file from `HEAD`, or on a deliberate mutation that hits the assertion named.

| # | Resolution | Proof |
|---|---|---|
| C1 | **Fixed.** A status file applies only if its `target` is the directory `current` points to now; anything else is stale and changes nothing. | 2 new agent tests go red on `HEAD` at the `current` symlink assertion. A third test (two releases in one interval) is a regression guard and passes on both. |
| I1 | **Fixed.** The watermark moves only from installs and `current`'s signed manifest, never from status-file numbers. Status files are parsed strictly; an invalid one is reported and ignored. The status dir is `0o2770`, group `logstash` when the agent runs as root. | Red on `HEAD` and under 3 single mutations. The setgid bit is not verified on Linux as root. |
| I2 | **Fixed.** `actions.rb` runs for shadow rows. They skip drop and sampling, but redaction always applies. | Logstash test; the mutation "shadow skips redaction" goes red at the shadow secret assertion. |
| I3 | **Fixed.** Redaction removes every storage shape of a dotted path: nested, a literal dotted key inside an object, top level, and array index. | Logstash test; reverting to the old two-path removal goes red at `dotted_inside`. |
| I4 | **Fixed.** The scrubber now catches full JWTs, secret-named key=value pairs, IPs inside key=value and with a port, IPv6, odd emails, and digit-free or hex secrets. The self-check metric is renamed and §6 of `01-CORPUS-REPLAY.md` corrected. Side fix: `password=<*>` was being flagged. | 45 tests red on `HEAD`. On both real bundles: 0 new false positives and 0 newly caught, so this is a no-regression result, not a detection rate. |
| I5 | **Fixed.** The activation check now ships 132 condition vectors and 20 precedence vectors on the standard release, and event vectors compare the whole row. | Logstash test: 4 separate engine mutations each make the release refused with `conformance_mismatch` (gte→gt, neq true on mismatch, not(unknown)=true, resolver ignoring conditions). The real engine goes live. |
| I6 | **Fixed** with three-valued logic, identical in Python and Ruby. `neq`/`not` never fire on a missing or mistyped field; null and empty children are rejected; depth is capped. | 15 of 29 new tests red on `HEAD`. Ruby parity rests on the I5 vectors and their mutants. |
| I7 | **Fixed.** All-deferred is not a failure, and deferred SNMP pipelines are no longer recorded as applied. | Red on `HEAD` and under mutation. |
| I8 | **Fixed.** The served seq moves only after the archive and the row exist; the unique constraint is the claim. Side fix: a shared `.part` temp path collided. | 3 failure-injection cases red on `HEAD` (`assert 2 == 1`). |
| I9 | **Fixed** on both sides. The identity is computed before any `event.set` and falls back to a uuid; the renderer sends a held event without an id to the backstop. | Two Logstash tests: removing the fallback goes red at the id assertion; removing the render guard writes to the holding file. |
| I10 | **API fixed, not wired.** The new risk reasons exist, but nothing calls `record_widening` with flow context yet: `bundle_compiler` never calls it, and the replay has no flows. | Unit tests plus 1 mutation. **Phase 2 must wire it** where widening meets bindings. |
| I11 | **Fixed.** Positioned events hash source identity plus position values, so a redelivery gets the same id. | Logstash test; reverting to the whole-event hash goes red at `pos_a == pos_b`. **Still unknown:** whether the Logstash `file` input emits `log.offset` at all. |
| I12 | **Fixed** by refusing `\` and `"` in LSCL values. | A unit test goes red under the old escaping. |
| M1-M3 | **Open: MA to decide** a cost per event and the pipelines to measure it on. | none |

Still open from the fixes:
- If Logstash refuses a release at startup, it reports `no_release` with `failed_seq` set, and the agent shows that as pending rather than failed.
- The legacy `get_config_changes` path has no direct test.
- `detected_pii_literals_remaining` is kept as an alias until `test_decision_corpus_replay.py` reads the new name.

## Review of the fixes, 2026-12-21

An independent review of the fix diff in both repos found 1 critical and 3 important problems that the fixes introduced. All are now fixed, and each new test is proven to fail under a single mutation.

| # | Problem in the fix | Resolution | Proof |
|---|---|---|---|
| F1 critical | The I11 identity used only source and position. Two hosts reading the same path, a rotated file, or two Kafka topics produced the same holding id, and the create-only holding output silently lost the second record. This sits on the primary use case (unstructured data lands in holding). | Identity now also hashes the origin fields that are present (`host.id`, `host.name`, `agent.id`, file inode, device id, fingerprint, `kafka.topic`) and the record's own content. Ephemeral ids are left out because they change on the restart that causes redelivery. | Logstash test: redelivery keeps its id; other host and other line each get a new one. Removing the origin fields or the content each goes red at `len(set) == 3`. |
| F2 important | When Logstash refused `current` at startup, it reported `no_release` with `failed_seq` set, and the agent showed pending forever. | The agent treats `no_release` with `failed_seq` as a failure of `current`. | Agent test; the mutation "only `failed` counts" goes red. |
| F3 important | Redaction converted the whole event once per path, on the hot path. | One conversion per event; all refs collected first. | Covered by the redaction tests. Cost not measured separately (M3). |
| F4 important | Removing two array indexes from one array shifted the second one, so a secret survived and the wrong item was deleted. | Refs are removed deepest and highest index first. | Logstash test with `list.0` and `list.2`; removing in collected order goes red with the secret present. |
| F5 | A shadow row with `raw_vault` wrote the unredacted copy to the vault. | Shadow rows never write the raw copy. | Logstash test; mutation goes red at `_raw`. |
| F6 | A `record_widening` call that omitted the absorbed set was treated as absorbing nothing (fails open). | Omitted now means unknown and forces re-decision (`absorbed_flows_unknown`). Tests and the replay pass `[]` explicitly; the replay binds no flows. | Unit test plus mutation. |
| F7 | An overtaken publish still poked agents toward a seq their watermark refuses. | Agents are poked only if the served-seq pointer moved. | Unit test plus mutation. |
| F8 | `react@18.2.0` was classed as an email. | The email host must start with a letter. | Unit test plus mutation. |
| F9 | The `inf_a != inf_b` check could never fail. | Kept as a sanity check. I9 is guarded by the id assertion, now placed first; removing the fallback goes red there with `_rubyexception`. | Mutation run. |

Accepted, not changed:
- **Python and Ruby disagree on lists or dicts containing a bool compared with an int.** The fuzz found 47 of 20,000 cases, all with containers. This predates the fixes. Phase 2 should reject container values in `eq`/`neq`/`in`, or compare them strictly.
- **Refusing every backslash rules out Windows paths.** No Windows host is targeted; revisit if one is.
- **The new secret key names flag `auth=failed` as a secret.** This lowers template quality but not safety.

The parity test's mutation anchor named the old `gte` text and was updated to the new one.

## /code-review of the follow-up fixes, 2026-12-21

Three important findings, all fixed. Each test fails under a single mutation of its fix.

| # | Problem | Resolution | Proof |
|---|---|---|---|
| R1 (security) | Narrowing the email rule (F8) stopped `root@10.0.0.5` from counting as PII. | A `user@` prefix is stripped before the IP check, so a user at an IP or IP:port (v4 or bracketed v6) is an IP literal. `react@18.2.0` still is not. | Unit test; removing the strip goes red at `root@10.0.0.5`. |
| R2 (security) | If redaction raised, the ruby filter passed the event on unredacted, with `[event][original]`. The contract accepted any non-empty redact string. | (a) The compiler accepts only dotted paths with non-empty segments and no brackets, or well-formed `[a][b]` references. (b) `actions.rb` drops the event if redaction raises, catching Ruby and Java exceptions. | 7 rejection cases in a unit test. A Logstash test bypasses the compiler: `[attributes][card` raises and is dropped. Removing the rescue delivers it with the secret, and the test goes red. A `.` path turns out to be a no-op in Logstash 9.5.2, and the secret is still removed. |
| R3 | The identity origin fields (F1) missed the OTel layout, so two EDOT hosts could still collide. | Added `resource.attributes.host.*`, `service.instance.id`, `agent.id` and `attributes.log.file.*`. | Logstash test with OTel pairs: two hosts at the same position differ, and Kafka topics differ. A Kafka redelivery check proves those events take the positioned path. Each mutation goes red. |

The first version of the Kafka case was not positioned (no OTel shape), so removing `kafka.topic` left it green. The case was rebuilt and now goes red.

Suites after R1-R3 (2026-12-21 20:07-20:20):

| Suite | Result |
|---|---|
| Fast Python | 228 passed |
| Agent | 1,212 passed |
| End-to-end | 1 passed |
| Logstash | 15 of 17 passed in the full run; the other 2 passed when rerun alone |

The 2 failures in the full run:
- **Reload test:** a race in the test. It reads `poller_count.txt` after the file appears but before Logstash has written to it. The test code is unchanged.
- **Benchmark swap limit:** 1,022 ms against a 1,000 ms limit. Measured slowest swap so far: 786, 1,022 and 920 ms. The limit has almost no margin, and these fixes do not touch the swap path.

Both are flaky. Phase 2 should fix the race and set the swap margin together with M1-M3.

## Open items, worked through 2026-12-21

| Item | Outcome | Evidence |
|---|---|---|
| M1-M3 cost budget | **MA decided:** the decision layer (routing filter plus action tail) may cost **at most 50 µs of worker CPU per event**, from Logstash's own per-plugin timing. Throughput is reported, not gated, because the benchmark is input-bound. The match-only 10.7 µs gate is removed; the per-stage breakdown is still printed. | Measured on current code: 41.3 + 2.0 = 43.3 µs. The largest stages are field-set hash 14.8, profile detection 10.7 and match 9.2. A busy-loop mutation gives 145 µs and goes red at the budget assertion. |
| Swap limit | **MA decided: 2 s** (was 1 s), poll included. Events in between keep the previous release whole, so a slower swap costs no correctness. | Slowest swap per run: 760, 786, 920, 1,022 ms. |
| Reload test race | **Fixed.** The test waits for a number in `poller_count.txt`, not just for the file to exist. | — |
| Status dir on Linux as root | **Verified.** | `python:3.12-slim` running as root, with the agent's own `_ensure_bundles_layout` called on a pre-existing `0777` dir: the result is `2770`, group `logstash`. The `logstash` user can write a status file, which inherits group `logstash`; another user is refused. |
| Does the `file` input emit `log.offset`? | **No.** `logstash-input-file` 4.4.7 in 9.5.2 sets only `[host][name]` and `[log][file][path]` (`file.rb:332-380`). | Events read by Logstash's own `file` input are never positioned, so a sincedb replay after a crash creates duplicate held documents. Filebeat and Elastic Agent send `log.offset` and are covered. **Known limit, phase 2:** add the offset ourselves, or document it. |
| Python/Ruby container compare | **Fixed by refusal.** `eq`/`neq`/`in` targets must be a string, finite number, boolean or null. Lists, dicts and NaN are rejected when a release is compiled, so they never reach Ruby. | Unit tests plus a mutation. |
| I10 widening wiring | **Phase 2.** It needs bundle_compiler to compute what each widening absorbs. | — |
