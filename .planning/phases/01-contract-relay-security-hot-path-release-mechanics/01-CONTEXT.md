# Phase 1: Contract, Relay Security & Hot-Path Release Mechanics - Context

**Gathered:** 2026-12-19
**Status:** Ready for planning

<domain>
## Phase Boundary

Deliver the foundational schemas, universal event-kind fingerprinting engine, literal-template PII scrubber, linear-time value-condition AST evaluator, cryptographically signed release-bundle pipeline (`LogstashUI` → `LogstashAgent`), and atomic `< 1s` JRuby hot-path matcher/lookup engine (`H4`, `R9`) for Logstash 9.5+ — empirically validated across all 29.7M OTel demo records (including the 50.8% empty/structured-body records skipped in Spike 001), 10k–100k decision entries, and live adversarial port-9500 tests against `LogstashAgent`.

UI views/forms for flow authoring and Elasticsearch `holding` poll/replay loops belong to **Phase 2**. Ground-truth `H3` dataset adjudication and EIS egress gates belong to **Phase 3**, and live EIS classification belongs to **Phase 4**.

</domain>

<decisions>
## Implementation Decisions

### Flow & Archive Contract (`Q1`, `Q2`, `FLOW-01`)
- **D-01 (`Q1` — Single winning flow, composite actions allowed):** Every incoming event resolves to **one winning flow** (determined by human-ordered flow precedence and optional value conditions), avoiding hot-path `clone` deep-copies and multi-pipeline `send_to` persistent-queue backpressure. A single flow definition may declare a deterministic composite action/output chain (e.g., `redact` → `elasticsearch` + `object_storage`) — **Reversibility:** costly — changing `decisions.json` and `@metadata[decision]` from single-winner to multi-flow fan-out touches bundle compilation, JRuby hot-path execution, and Phase 2 holding-replay deduplication.
- **D-02 (`Q2` — Redacted archive default + explicit High-trust raw vault):** Standard archive sinks receive **post-redaction** event payloads so object storage never becomes an accidental GDPR/PCI store. Raw unredacted archival is permitted only when an operator explicitly configures a High-trust human-approved raw-vault flow (dedicated bucket/KMS) — **Reversibility:** one-way — once raw unredacted customer PII is written into immutable S3 object blobs, single-record erasure requires rewriting historical archive objects.

### Universal Fingerprinting & `R10` Template Widening (`Q3`, `FPR-01`, `FPR-02`, `FPR-03`)
- **D-03 (`FPR-01` — Normalized payload keys + full 29.7M OTel replay):** Fingerprint keys follow `source_identity + normalized_payload_fieldset_hash + template_id@version`. Strip volatile envelope/resource/trace keys (`@timestamp`, `trace_id`, `span_id`, `host.*`, `k8s.pod.*`, `agent.*`); when `message`/`body` is empty or structured, synthesize the structural template from `event.name`, `event.action`, `log.logger` / `otel.scope.name`, and JSON body key structure while hashing normalized payload attribute key-paths. Validate cardinality against all **29.7M** OTel demo records (closing Spike 001's 15.1M empty/structured-body gap) in Phase 1 before freezing normalization rules — **Reversibility:** costly — altering canonical key normalization invalidates persisted fingerprint IDs across `LogstashUI` and deployed node bundles.
- **D-04 (`Q3` / `R10` — Pin `v1` active on nodes + risk-gated re-decision):** Version mined templates (`id@vN`) and **keep `id@v1` active in deployed bundles while widened `id@v2` awaits decision**, so existing `v1` traffic continues hitting cache at 99.9%+ with zero `holding` surge. Always force re-decision when the prior binding is High-trust (`drop`/`sample`) or when head tokens / wildcard ratios erode past threshold; auto-carry benign tail-slot generalizations on non-lossy flows.

### Template PII & Signed Relay Security (`Q5`, `R9`, `PRIV-01`, `SEC-01`, `SEC-02`)
- **D-05 (`Q5` / `PRIV-01` — Wildcard `<*>` promotion + singleton hold):** Before compiling any fleet bundle, scan newly mined Drain3 template literal tokens for high-entropy strings, secrets, emails, PANs, and PII patterns; promote flagged literal tokens directly to Drain3's `<*>` wildcard (updating `tree.json` when token `0` changes and running conformance checks so hot-path matching never breaks) AND hold singleton (`count < min_support`) templates out of automatic bundle compilation unless manually pinned by an operator.
- **D-06 (`R9` / `SEC-01`, `SEC-02` — Asymmetric Ed25519 signing + monotonic `release_seq` + live port-9500 gate):** `LogstashUI` signs release manifests with **Ed25519** (`cryptography>=46.0.6`); `LogstashAgent` holds only the pinned public verification key, enforces strictly increasing `release_seq` (manual rollbacks in `LogstashUI` re-sign the target snapshot with a newly incremented `release_seq`), verifies per-file SHA-256 hashes and embedded Python-vs-JRuby conformance vectors before atomic swap, and must pass live adversarial port-9500 auth/path-traversal/tamper/replay checks against the Docker/smoke `LogstashAgent` harness (`LogstashAgent#11`, `LogstashUI#218`) — **Reversibility:** costly — changing bundle signature envelopes breaks wire compatibility between `LogstashUI` and deployed `LogstashAgent` instances.

### Atomic Hot-Reload & Fleet Rollout (`H4`, `SEC-03`)
- **D-07 (`H4` — Unified JRuby `AtomicReference` bundle snapshot, benchmarked vs. `translate`):** Replace the unsynchronized two-stage `JRuby matcher → Logstash translate` split with a single unified JRuby filter holding `{schema_profiles, masks, tree, templates, decisions}` behind one `java.util.concurrent.atomic.AtomicReference`. `LogstashAgent` unpacks verified releases into immutable `release_<seq>/` directories and flips a `current` symlink (`OTEL-RULINGS` `R-45`); a throttled background/check loader builds the new immutable snapshot off-lock and swaps the pointer in `0 ms` worker stall with zero template-vs-decision version skew. Benchmark head-to-head against `translate` at 10k, 50k, and 100k rows in Phase 1 (`H4`).
- **D-08 (Fleet bundle transport — Poke + check-in pull):** Follow `PipelineManager/artifacts.py` + `agent_api.py` patterns under `gevent`: `LogstashUI` compiles and signs a release once, sends a lightweight port-9500 poke (`agent_client.py`) to online agents for `< 1s` pull, and includes `target_decision_release_seq` in periodic `agent_api.py` check-in replies so NAT'd or temporarily offline agents self-heal automatically without blocking `LogstashUI` worker greenlets.

### Receiver Schema Profiles & Source Identity (`RECEIVER-INTERFACE-0.5.md` Q3, `R-03`, `R-27`)
- **D-09 (Read-only declarative `schema_profiles` in bundle):** Bundle ships data-driven `schema_profiles` (`otel_native`, `ecs_beats`, `syslog`) specifying ordered read paths for body, structural discriminators, payload attribute roots, and ignored envelope prefixes **without mutating** the outgoing event (preserving `OTEL-RULINGS` `R-03` `logs-*.otel-*` compatibility and turning Aaron's pending `RECEIVER-INTERFACE-0.5.md` Q3 event-shape answer into a data-only profile update).
- **D-10 (Instance-free workload `source_identity` fallback chain):** To honor `OTEL-RULINGS` `R-27` ("no service name anywhere; every process names itself") without multiplying fingerprints 50x across hosts (`R-10`), `source_identity` resolves via an instance-free workload chain: `service.name` (ignoring bare `unknown_service`) → `otel.scope.name` / `event.dataset` → K8s workload controller (`deployment` / `daemonset` / `statefulset`) → `process.executable.name` / `syslog.appname` → `input_tag`. Explicitly forbid `host.name`, `pod.name`, `container.id`, and IP addresses in `source_identity`.

### Cache-Miss Privacy & Deterministic Holding Metadata (`r3.6` vs. `ADR-06`, `HOLD-01`)
- **D-11 (Lossless restricted `holding` default + opt-in per-source pre-scrub):** Drain3 `masks.json` pre-masking executes **strictly transiently in memory** for lookup (never mutating the event). By default, cache misses write unmutated to a restricted, short-TTL internal `holding` data stream (with deterministic redaction enforced on every `LogstashUI` sample view, Phase 4 EIS egress, and Phase 2 flow replay so clean logs replay 100% losslessly into `logs-*.otel-*`), paired with an optional per-source high-precision PII/PAN hot-path pre-holding scrub toggle for strict environments.
- **D-12 (Hot-path deterministic `holding_doc_id` + miss metadata):** On every cache miss, Phase 1's hot-path filter stamps `[@metadata][holding_doc_id]` (deterministic content/event hash) plus candidate `source_identity` and normalized keyset metadata so Logstash → `holding` retries and Phase 2 replay/delete operations are idempotent from day one.

### Hot-Path Value-Condition AST Engine (`ADR-03`, `FLOW-01`, `Q7`)
- **D-13 (Linear-time declarative AST, zero regex/eval):** Value conditions (`status >= 500 → ops`, else `access-s3`) compile to a JSON predicate AST supporting only linear-time operators (`eq`, `neq`, `in`, `gt`/`gte`/`lt`/`lte`, `exists`, `prefix`/`suffix`/`contains`, `byte_len` anti-spoofing bounds, boolean `all`/`any`/`not`) — no regex or script `eval`. Both Python (`LogstashUI` + replay) and JRuby (hot path) execute the identical AST, verified by bundled conformance vectors.
- **D-14 (False on type mismatch + ordered fallthrough):** Missing fields or runtime type mismatches (e.g., string `"ERR"` against `>= 500`) never raise exceptions; they evaluate to `false` and fall through the human precedence chain to an explicit fallback flow (or `holding` if all bindings on that fingerprint were conditional).

### Object-Storage Scope, Spike Bug Fixes & Django Placement (`R-08`, `R-09b`)
- **D-15 (`R-08` provider union + Spike 001/003 bug closure):** Model archive outputs in `FLOW-01` as a provider-tagged `object_storage` union (`s3` active in v1, `gcs` schema-reserved behind two-plugin capability check, `azure` rejected by schema validator per `OTEL-RULINGS` `R-08`). Audit and fix both Spike 001's unreviewed `R10` generalization counting logic and Spike 003 `r3.15`'s empty-token matcher edge case with unit regression tests during Phase 1 promotion.
- **D-16 (Package placement inside `PipelineManager/` per `R-09b` D1):** Implement the Python deterministic decision-layer package inside `src/logstashui/PipelineManager/` (e.g., `src/logstashui/PipelineManager/decision_layer/`) alongside `artifacts.py`, `agent_api.py`, and `agent_client.py`, adhering to `OTEL-RULINGS` `R-09b` D1.

### Claude's Discretion
- Exact `min_support` default integer (e.g., `2` or `3` occurrences) and entropy threshold constants for `D-05` singleton hold and `<*>` literal-PII promotion, provided they are configurable and tested against Spike 003's 64-fingerprint fixture.
- Exact cryptographic hash truncation length for `normalized_payload_fieldset_hash` and `holding_doc_id` (e.g., 64-bit/128-bit BLAKE2b or SHA-256 prefix) balancing dictionary compact size at 100k rows against collision resistance.
- Exact background stat/check interval (e.g., `500 ms`–`2 s` + optional agent signal) for `AtomicReference` symlink refresh inside the `< 1s` target after bundle unpack.

### Claude review of the routing decisions, 2026-12-20 (evidence, read from source)

Read from `logstash-filter-translate-3.5.1`, as shipped in the `docker.elastic.co/logstash/logstash:9.5.2` image
(`lib/logstash/filters/dictionary/file.rb`, `fetch_strategy/file.rb`, `translate.rb`):
- **Reload stalls every worker for the full parse.** `merge_dictionary` / `replace_dictionary` take the write lock
  *before* `read_dictionary`, so the file read and JSON/YAML parse run under the lock. Every lookup takes the read
  lock, so all workers wait out the whole parse. The reload itself runs on the plugin's scheduler thread, not a
  worker. This backs `D-07` (build off-lock, swap a pointer). H4 must still measure the stall at 10k/50k/100k rows,
  because nobody has timed it yet.
- **The default `refresh_behaviour` is `merge`, which never removes a key.** A revoked or reassigned fingerprint
  that is deleted from the file keeps its old decision until the pipeline restarts. Any `translate` path, including
  the H4 baseline, needs `refresh_behaviour => "replace"`. Spike 002's `matcher.conf` uses the default, so it has
  this bug.
- **Structured values work.** A JSON dictionary value can be an object, and it is `deep_clone`d on every hit.
  That cost goes into the H4 per-event number.
- **The skew in `D-07` is real.** Spike 002's `template_match.rb` loads templates in `register()` only, so templates
  change only on a pipeline restart while `translate` reloads the decisions on its own timer.

- **D-17 (DECIDED by MA 2026-12-20): flows as data.** A flow is a row in the release bundle, and a fixed action tail
  plus a closed set of sinks execute it from `@metadata`. Adding or editing a flow needs no reload. A new sink or a
  new action type is a pipeline-config change, delivered as a reload through LogstashAgent's existing config path.
  Per-sink isolation is deferred until a sink is shown to stall. — **Reversibility:** costly. Moving to pipeline per
  flow later changes bundle compilation and the generated pipeline config, but not the fingerprint keys.

**H4 measured, 2026-12-20 (spike 004, `.planning/spikes/004-routing-hot-reload/README.md`).** Logstash 9.5.2,
8 workers, 10k/50k/100k-row releases swapped under load:
- **H4 result (D-17 holds):** A fixed tail carried out all eight actions from row data on 204k events, with every check
  passing in both arms: ES only, ES + archive, archive only, drop, redact, sample, shadow, holding.
- **H4 result (D-07 holds, with one correction):** The snapshot arm's swap stall is 20–35 ms per batch at any size, against a
  23 ms no-swap control (p99 ≤ 4.1 ms in both). That is not "0 ms": GC from the off-lock parse shows through. Every
  release was live within 0.62 s. There was no template/decision skew across renumbered releases, and no event
  was lost.
- **translate is ruled out as the hot-path reload.** Its stall grows with rows: 309–497 ms at 100k, about
  3–5 µs/row. Rows applied up to 2.0 s after a swap (fails "< 1 s"). It cannot ship template changes without a
  restart. Its default `merge` keeps revoked rows (mutant proven: 38,739 events). The lookup step also costs more:
  16.6 µs against the snapshot's 9.4 µs.
- **Still unmeasured:** a real ES/S3 sink stalling every flow (D-17's accepted trade-off); the Java-plugin cost;
  D-03 structured keys and D-13 value conditions on this path.

**Plan review corrections, 2026-12-20 (Claude, at MA's request).** These refine locked decisions; where the wording
differs from the text above, this block wins:
- **D-06, where conformance runs:** in Logstash, by the snapshot loader, before it makes a release live. LogstashAgent
  is Python and has no matching engine, so it cannot run the JRuby code the vectors test. The agent still verifies
  signature, sequence and digests before `current` moves, and moves `current` back if the release fails. A release
  waiting for a new sink or script is `pending`, not failed, and stays in place.
- **D-06, replay:** the agent compares `release_seq` with the highest it ever accepted, not with the active one.
- **D-06, key pinning:** the first key received is pinned, at enrollment or through the agent-encrypted check-in. Only
  a new enrollment replaces it, and that also resets the highest accepted seq. Phase 1 has no rotation.
- **D-07, reload:** a background poller with a process-wide guard, not a check inside `filter`. An idle pipeline must
  still pick up a revocation. Proven in Logstash 9.5.2 (spike 004 README, "Poller guard").
- **D-08, "live":** only Logstash's own status file makes a release live, never the symlink.
- **D-12, holding id:** the hash covers the whole event. It is repeatable when the event carries a position, such as a
  file offset. Without one, a per-event uuid is mixed in, because identical lines would otherwise collapse and break
  `D-11`'s lossless promise. After a crash those can appear twice, never zero times.
- **D-11, held event:** gains one `decision_layer` object with its candidate fingerprint parts; replay strips it.
- **No valid release on a node:** every event goes to holding, and the node reports `no_release`.
- **D-17, delivery:** the two `.rb` scripts travel in the signed release. The output section is rendered from a sink
  registry, with a backstop to holding. The archive is a side copy, not a competing destination (MA, 2026-12-20): it
  gets every matched event, and redaction, sampling and drop apply only on the way to the final destination. A raw-vault
  flow saves the event before processing, in `@metadata`, so it needs no `clone` and keeps its other sinks.
  **Default: redacted (decided by MA 2026-12-20).** Raw is opt-in per approved flow, as `D-02` says.
- **Redaction** always removes `[event][original]` as well. Logstash's ECS mode keeps the full raw line there, so
  removing named fields alone leaked every one of them (tested in 9.5.2).
- **Sampling** uses an event-identity hash, not message text (spike 004's shortcut kept or dropped identical messages
  all together).

**How a flow becomes Logstash config (D-17, background).** GSD fixed *which* flow wins (`D-01`) but not *how*
the winning flow is executed. The sources disagree. Design §4.4 has a fixed action tail driven by `@metadata`.
Review log r3.5 has one downstream pipeline per flow. This decides whether the "< 1 s, no restart" goal in success
criterion 2 holds:
- **Flows as data (fixed tail, closed set of sinks):** a flow is a row (action list, ES index or data stream,
  archive prefix, redact paths). The outputs read those values from `@metadata`. Adding or editing a flow ships in
  the bundle with no reload. Only a new *sink* (a new cluster, a new bucket) or a new *action type* changes config,
  and that goes through LogstashAgent's existing pipeline-config path as a reload. A stalled sink blocks every
  flow, the same as today.
- **Pipeline per flow:** a stalled sink is isolated until that pipeline's queue fills. But every new flow is a new
  pipeline (a config change and a reload), so the < 1 s goal would cover only fingerprint reassignments. Design §3.2
  also measured that `pipeline` output blocks the sender once the downstream queue fills.
- Claude recommends **flows as data**. Add per-sink isolation later, only for a sink shown to stall.

</decisions>

<canonical_refs>
## Canonical References

**Downstream agents MUST read these before planning or implementing.**

### Project Rulings & Architecture Decisions
- `.planning/HANDOFF-gsd-intent-decision-layer-2026-12-19.md` — Locked owner decisions (`ADR-01`..`ADR-08`), open questions (`Q1`..`Q8`), and warning against using 2026-12-18 simulated spike verdicts.
- `.planning/OTEL-RULINGS.md` — Carried OPIP/LogstashUI rulings, especially `R-03` (OTel-native `logs-*.otel-*` output integrity), `R-08` (AWS S3 now, GCS soon, Azure blocked), `R-09b` D1 (`PipelineManager/` placement), `R-10`/`R-27` (50-host sharing & self-named processes without assumed `service.name`), and `R-45` (versioned directories + `current` symlink swap).
- `.planning/RECEIVER-INTERFACE-0.5.md` — Pending interface questions for Aaron's Logstash OTel receiver (especially Q3 event shape and Q4 `logs-*.otel-*` output), explaining why `D-09` uses data-driven `schema_profiles`.
- `.planning/ingest/design-snapshot-2026-12-19.md` — Intent decision layer design (`r3.15`), §3–§7 hot-path/bundle mechanics and §12 review log (`r3.5`–`r3.15`).

### Empirical Spike Evidence & Reference Prototypes
- `.planning/spikes/001-fingerprint-cardinality/README.md` — Real-order 14-day replay evidence (14.65M text records vs. 15.1M un-replayed empty/structured OTel records, regex pre-masking necessity, `R10` widening counts).
- `.planning/spikes/001-fingerprint-cardinality/replay_real_order.py` — Reference real-order Drain3 replay & `R10` counting implementation to audit/fix under `D-15`.
- `.planning/spikes/002-template-matching-throughput/README.md` — Logstash 9.5.2 benchmark (`8.0–10.7 µs/event`), Joni `\b` + `[0-9]` mask boundary lesson, and 204k-line Python/JRuby conformance invariants.
- `.planning/spikes/002-template-matching-throughput/logstash/template_match.rb` — Existing JRuby hot-path matcher prototype (currently `register()`-only load, `message`-String-only check) to evolve into the `D-07` unified `AtomicReference` engine.
- `.planning/spikes/002-template-matching-throughput/logstash/conformance.py` — Python-to-JRuby conformance harness reference.
- `.planning/spikes/003-decision-model-agreement/README.md` — Attribute-held sensitivity evidence (`ADR-06`: `checkout:1`, `email:1`, `payment:1`, `payment:2`), 13/64 singleton examples, and `r3.14`–`r3.15` single-token mask / empty-token bug notes.

</canonical_refs>

<code_context>
## Existing Code Insights

### Reusable Assets
- `src/logstashui/PipelineManager/artifacts.py`: Proven `gevent`-safe single-flight DB locking, `.part` → `os.replace` atomic disk writes, SHA verification, and `BoundedSemaphore` streaming with `Retry-After` backpressure — directly reusable for serving signed decision bundles to `LogstashAgent` fleets (`D-08`).
- `src/logstashui/PipelineManager/agent_client.py`: Per-connection `Authorization: ApiKey <key>` (`Connection.agent_inbound_key`) and embedded `LOGSTASH_AGENT_API_KEY` header resolution for port-9500 pokes (`D-06`, `D-08`).
- `src/logstashui/PipelineManager/agent_api.py`: Enrollment and periodic agent check-in JSON protocol where `target_decision_release_seq` can piggyback cleanly (`D-08`).
- `src/logstashui/Common/encryption.py` & `pyproject.toml` (`cryptography>=46.0.6`): Existing encrypted credential storage and native `cryptography.hazmat.primitives.asymmetric.ed25519` support with zero new Python dependencies (`D-06`).
- `bin/smoke_agent_modes.sh`, `bin/smoke_agent_modes_django.py`, and `docker/docker-compose.smoke.yml`: Existing multi-mode `LogstashAgent` smoke harness to extend with `SEC-01` / `R9` live port-9500 adversarial security and bundle-verification tests.

### Established Patterns
- **Gevent worker concurrency (`artifacts.py`):** `LogstashUI` runs under Gunicorn `gevent` workers with per-process `LocMemCache` (no Redis); cross-worker coordination (`release_seq` allocation, active bundle pointers) must live in Django DB transactions / conditional `UPDATE`s, never `django.core.cache`.
- **Offline/air-gapped packaging (`packaging/offline/`):** All Phase 1 additions must rely on already-bundled dependencies (`cryptography`, `regex`, `pyyaml`, stdlib) or update wheel freeze scripts cleanly; zero cloud/EIS dependency is allowed in Phase 1 or Phase 2 (`ADR-04`).

### Integration Points
- `src/logstashui/PipelineManager/decision_layer/` (new subpackage per `D-16`): Flow/bundle schemas, universal fingerprinter (`schema_profiles` + Drain3 + structural OTel keys), `<*>` literal-PII template scrubber, linear-time AST evaluator, Ed25519 bundle compiler/signer, and Python conformance runner.
- `src/logstashui/PipelineManager/urls.py`, `agent_api.py`, `models.py`: Check-in metadata extension (`target_decision_release_seq`, agent applied `release_seq` telemetry) and authenticated bundle download endpoint.
- JRuby hot-path filter artifact + `H4` benchmark harness: Unified `AtomicReference` snapshot filter + Logstash 9.5+ benchmark comparing 10k/50k/100k snapshot swaps against `translate`.

</code_context>

<specifics>
## Specific Ideas

- **Pin-until-decided `R10` routing (`D-04`):** Keep `id@v1` active in the shipped routing tree while `id@v2` is undecided so old traffic continues hitting cache without spiking `holding`, while only newly widened token variants fall through to `holding`.
- **Wildcard promotion over `[REDACTED]` literals (`D-05`):** Scrubbing literal secrets/PII inside `templates.json` must promote tokens to Drain3 `<*>` (and re-index `tree.json` if token 0 was promoted) so incoming live events still match the template on the hot path.
- **Versioned directory + `current` symlink (`D-07`, `R-45`):** Match `OTEL-RULINGS` `R-45` (`W-09`) on `LogstashAgent` disk layout — unpack and verify `release_<seq>/` beside the active release, run self-check, swap `current` symlink atomically, and retain `n-1`/`n-2` verified directories.

</specifics>

<deferred>
## Deferred Ideas

None — all surfaced gray areas belonged directly to Phase 1's contract, fingerprinting, security, and hot-reload boundary (`Phase 2` owns UI views/holding replay, `Phase 3` owns `H3` dataset adjudication & EIS egress gates, `Phase 4` owns off-path EIS classification & sibling clustering, `Phase 5` owns `H1b`/`R8`/flood resilience).

</deferred>

---

*Phase: 1-Contract, Relay Security & Hot-Path Release Mechanics*
*Context gathered: 2026-12-19*

### Review corrections, 2026-12-21 (after phase 1 execution; see 01-REVIEW-CLAUDE.md)
- **D-14 holds under negation.** Conditions are three-valued: a missing field or a type mismatch is *unknown*. `not` of unknown is unknown, `all` is false if any child is false, and `any` is true if any child is true. At the top, unknown is no match. Before this, `neq` and `not` matched on a missing or mistyped field, so a destructive flow could fire on the wrong events.
- **Shadow rows are redacted.** Shadow skips drop and sampling only. Its events are still delivered, so redaction must run.
- **The activation check tests the engine, not just the release.** `conformance.json` also carries condition (`ast`) and precedence (`resolve`) vectors, because a release's event vectors may never reach a bound fingerprint.
- **A held event's id comes from its position when it has one** (source identity plus position values), not from the whole event, which includes a fresh `@timestamp` on redelivery.
- **Only `current` decides.** The agent acts on a status report only if it names the release `current` points to, and moves the watermark only from releases it verified itself.
- **Cost budget (MA, 2026-12-21):** the decision layer may cost at most 50 µs of worker CPU per event (routing filter plus action tail), measured from Logstash's per-plugin timing. Throughput is not a gate, because the benchmark is input-bound. A new release must take effect within 2 s.
- **Known limit:** Logstash's own `file` input does not emit `log.offset`, so its events use the unpositioned identity, and a sincedb replay can duplicate held documents. Filebeat and Elastic Agent events are positioned.
