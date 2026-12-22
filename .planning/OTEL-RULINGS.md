---
title: OTel app — rulings carried from OPIP, and what is lost
date: 2026-12-15
status: written by Claude for MA (merge plan item 0.6). Rulings are MA's; quoted, not paraphrased, where a source has words
source_oracle: OPIP tag opip-reference-v1 (michael-albert-elastic/OPIP @ ab3ca3b)
---

# OTel app — rulings carried from OPIP

**Why this file is not `REQUIREMENTS.md`.** GSD's `/gsd:new-project` decides a project exists only by
`.planning/PROJECT.md`; without it, it generates a fresh `REQUIREMENTS.md` over whatever is there. So the rulings
live here, and the generated `REQUIREMENTS.md` must copy every row below whose status is **CARRIED** or
**CHANGED** into its "Constraints" / "Out of Scope" sections, word for word, with its R-number. Run
`/gsd:new-project` (in Gemini) with `@.planning/OTEL-RULINGS.md` as input, then a goldfish MISSING pass of the
generated `REQUIREMENTS.md` against this file.

**How to read a row.** *CARRIED*: holds in LogstashUI as written. *CHANGED*: holds, with the change stated.
*LOST*: deliberately not carried; recorded so nobody rebuilds it or believes it still holds. *CONFLICT*: two
rulings disagree and MA must rule. Paths in "Source" are in the OPIP repo at `opip-reference-v1` unless they start
with `vault:` or `memory:` (MA's Claude project memory for OPIP).

Sources read: the merge plan `.planning/MERGE-INTO-LOGSTASHUI-PLAN-2026-12-12.md`; `docs/design/adr/ADR-001`,
`ADR-002`, `ADR-003`; `docs/design/onboarding-wizard-2026-10-26.md` §2; `.planning/REQUIREMENTS.md`;
`.planning/SESSION-HANDOFF-2026-07-22.md`; memory files `project-opip-ops-only-scope`, `-no-target-access`,
`-one-backend-key`, `-default-all-no-names`, `-vendor-agnostic-guards`, `project-elastic-agent-default`,
`project-opip-merge-into-logstashui`, `project-opip-priorities`, `feedback-record-what-is-lost`.

## 1. Scope

| # | Ruling | Source | Status |
|---|---|---|---|
| R-01 | "OPIP works from an operations perspective: agents (zero-code auto-instrumentation) and what scripts can do. If a change needs application code, it is out of scope." | ADR-001 § Scope principle | CARRIED |
| R-02 | "SDK" is a valid choice meaning the app *already* exports OTel itself, so auto-instrumentation is not enabled; OPIP then gives the collector endpoint and OTEL_* settings. That is not a code change. | memory: ops-only-scope (MA 2026-11-19) | CARRIED |
| R-03 | "OTel only: ingest is the managed OTLP endpoint or the `elasticsearch` exporter with the OTel mapping, never the APM intake." | ADR-001 § Scope principle | CARRIED |
| R-04 | "Every OPIP install goes through a collector; remove the withheld direct option." (No agent direct to Elastic: filtering and byte meters are the point.) | ADR-001 #11 | CARRIED |
| R-05 | Primary target is EDOT; byte measurement "requires the EDOT collector distribution. Measurement architecture: configure `ratelimitprocessor` instances with `strategy: bytes` and effectively infinite `rate`/`burst` placed before and after the filter slot (REQ-30) in each pipeline; scrape `otelcol_ratelimit_request_size_sum` / `_count` from the collector's `:8888/metrics`; compute `(before - after) / dt` for filter savings, `after / dt` for upstream send rate… Upstream OTel Collector users are not supported." | CLAUDE.md Locked decisions; REQUIREMENTS REQ-35 | CARRIED. Scope: the **collector** distribution. R-06's "upstream OTel as the alternative" is about **agents** and recipes, so the two do not conflict |
| R-06 | W-10: "recipes, scripts, injection config and filters are vendor-neutral OTel. Only detection and verification queries are Elastic-specific. Default to EDOT where it exists, with upstream OTel as the alternative." | wizard §2 W-10 | CARRIED |
| R-07 | "Don't rebuild what Elastic ships." "If there is a package in place from Elastic use that, otherwise create materials." | merge plan § Rulings; memory: one-backend-key (MA 2026-11-20) | CARRIED |
| R-08 | The Logstash ingest layer is "an additional option alongside native OTel volume control, not a replacement for it." Why both: "The native-OTel option drops and dedups; only the Logstash option archives and rolls up." Object storage "means AWS now, GCS soon, Azure blocked"; GCS "needs installing two Elastic plugins" | merge plan § Decided (MA 2026-12-12); § What the merge is up against | CARRIED (new with the merge) |
| R-09 | Quick start = defaults; **Custom setup** = every choice, for hosts and one Kubernetes workload alike. Moving K8s to Quick start only "was tried and reversed the same day because it lost all per-workload options; don't propose it again." | memory: ops-only-scope (MA 2026-11-19) | CARRIED |
| R-09a | Priorities: "1. Onboarding agents. 2. Optimization: measuring and controlling the data being sent. Everything after that is undecided" — "if data can't be put into a system then nothing else in the platform matters." | memory: opip-priorities (MA 2026-11-03) | CARRIED: rank OTel-app work against it |
| R-09b | D1: "New `OTel` app plus existing apps. Onboarding (Quick start, Custom setup, keys, getting started) and collector health go in a new `OTel` app; volume features go into `Monitoring/` and `PipelineManager/`" | merge plan D1 | CARRIED (new with the merge) |
| R-09c | D2: OTel reaches Logstash through Aaron's Logstash OTel receiver; "OPIP does not spike an alternative." `logstashexporter` is a contingency only, not planned work | merge plan D2 | CARRIED (new with the merge) |
| R-09d | D3: "Spike first, lean towards one editor… the default is extending PipelineManager's graph editor" | merge plan D3 | CARRIED (new with the merge). Replaces OPIP's locked `@xyflow/react` canvas (L-14) |
| R-09e | D5: "All three real harnesses (containers, kind, Windows) on PRs that touch the OTel app, using path filters, on GitHub-hosted runners… Needs Cody's OK on runtime" | merge plan D5 | CARRIED (new with the merge); runtime OK pending (ADR-0001 §4) |
| R-09f | Proof oracle: every phase that ports OPIP behaviour asserts byte-equality against the golden corpus `opip-reference-v1`; "Any OPIP fix after the freeze must update the golden corpus first." | merge plan 0.3 and § Risks | CARRIED |
| R-09g | Spikes, setup tests and CI write to "a new disposable serverless project", never a shared cluster | ADR-001 #14 | CARRIED |
| R-09h | Destination: "upstream `elastic/LogstashUI`, through PRs against its release branches. Cody and Aaron agreed." Port style: "a native rewrite in Python/Django… Nothing from the TypeScript stack moves across as code." | merge plan § Decided | CARRIED (new with the merge). Which branch PRs target now is an open ADR-0001 question (§3) |
| R-09i | Purpose: "day-one time to value, closing the gap with Datadog and Dynatrace for Elastic SEs." | ADR-002 § Model | CHANGED: the purpose holds; the vehicle is LogstashUI, not a hand-off to Elastic product (L-19) |
| R-09j | OPIP's fate: "prove first, then freeze… It is archived module by module as each ported piece is PROVEN in LogstashUI." | merge plan § Decided | CARRIED (new with the merge) |
| R-09k | Scope: "all four areas: Quick start + Custom setup, volume measure/control, config authoring canvas, copilot + delivery." | merge plan § Decided | CARRIED (new with the merge) |
| R-09l | Package generation "moves server-side, which gives one testable source of truth" (OPIP builds packages in the frontend) | merge plan § What the merge is up against; inventory (Quick start) | CARRIED (new with the merge) |

## 2. Endpoints and install packages

| # | Ruling | Source | Status |
|---|---|---|---|
| R-10 | "OPIP sets up the Elastic backend. It never has a path to the machines that run the agents. Its endpoint output is one install package, and the same package may run unchanged on ~50 machines." | ADR-002 § Model | CARRIED |
| R-11 | "Packages pull them [binaries] at install time (artifacts.elastic.co, GitHub, Maven Central) with pinned checksums. No bundling" | ADR-002 #1 | CARRIED |
| R-12 | "One ingest-only key per package, made by the user up front from a ready-made request… Write-only. No expiry: revoke it to stop. No promotion step" | ADR-002 #2 | CARRIED. Privileges as ruled: "`create_doc` and `auto_configure` on the OTel patterns (the Elasticsearch exporter), plus `apm`/`event:write` (managed OTLP authorises with it, not with index privileges)"; the request is pinned by the corpus (`keys/`) |
| R-13 | The user makes the keys: "A key created with an API key 'cannot have any privileges'… so OPIP cannot mint it from a pasted key" (measured on ES 9.5.4, 2026-11-30). Don't re-propose app-minted keys. | ADR-002 #3; memory: no-target-access | CARRIED |
| R-14 | Report-back: "Through Elastic only: telemetry tagged `opip.collector.id` and `host.name`, plus one install-report log per host, sent through the local collector. The installer never calls OPIP" | ADR-002 #4 | CARRIED |
| R-15 | An install package carries no per-machine values; `opip.collector.id` "names an install, not a machine. Collector self-telemetry must carry `host.name`, or 50 collectors are indistinguishable." | ADR-002 § Consequences | CARRIED. The attribute name `opip.collector.id` is pinned by the golden corpus; renaming it is a decision for MA, not a port detail |
| R-16 | "Lab-only probes. Probes from the OPIP backend to a collector work only where both share a host" — design nothing that needs a path from the app to a target. | ADR-002 § Consequences; memory: no-target-access | CARRIED |
| R-17 | "OPIP cannot see failures. It sees what arrives in Elastic, never what failed. The arrivals view says so, and it takes an expected host count so the user can see 'N of M'." | ADR-002 § Consequences | CARRIED |
| R-18 | "The package is a secret. It carries an ingest-only key with no expiry, and its header says how to invalidate it." | ADR-002 § Consequences | CARRIED |
| R-19 | "Already-running JVMs… The package lists JVMs already running, and the arrivals view tells the user which ones need a restart." | ADR-002 § Consequences | CARRIED |
| R-20 | "Mirror override for machines without internet access: Deferred until an SE asks" | ADR-002 #7 | CARRIED (still deferred) |
| R-20a | Delivery v1 is the installer re-run: "Installer re-run (validate, swap, roll back). Fleet package and OpAMP deferred" | ADR-001 #4 | CARRIED; the swap is W-09's `current` link (R-45) |
| R-20b | Quick start order: "Linux hosts (collector plus Java injector) first; then Kubernetes; then Docker" | ADR-002 #8 | CHANGED: the merge plan's phase 2 ports Linux → Windows → K8s. That order is new with the merge: ADR-001 #17 had put Windows last ("after .NET on Linux and K8s"), and ADR-002 #8 did not list it. MA confirms the order when phase 2 is briefed |
| R-21 | D4: "Download now, Fleet later… No endpoint agent from LogstashUI: LogstashAgent is not extended to manage collectors, which keeps 'report back via Elastic only'" | merge plan D4 | CARRIED (new with the merge) |

## 3. Keys

| # | Ruling | Source | Status |
|---|---|---|---|
| R-22 | "I do not want to be creating multiple keys… A single key should be made and that does any of the backend work." Never a second key for backend work; widen the one key only to the measured need; refuse anything superuser-class. | memory: one-backend-key (MA 2026-11-20) | CARRIED. Supersedes ADR-002 #2b's "read-only" |
| R-23 | The per-package **ingest** key is separate from the backend key ("endpoint work"); both are made in one Dev Tools run. "Port both exactly as they are." | merge plan § Rulings; memory: one-backend-key | CARRIED |
| R-24 | The backend key is refused if it is "over-privileged, unverifiable, never expires or is rejected" (90-day expiry, named, with metadata). | ADR-002 #2b, as widened by R-22 | CARRIED; the verdict's branches are pinned by the corpus (`keys/backend-key-verdict`) |
| R-25 | "Undo removes only what OPIP created (rules), never packs." | memory: one-backend-key | CARRIED |

## 4. Instrumentation defaults

| # | Ruling | Source | Status |
|---|---|---|---|
| R-26 | "Default to all: users won't know their runtimes, so a Linux host instruments every runtime OPIP has an agent for… The recipe says how to narrow it later." | memory: default-all-no-names (MA 2026-11-19) | CARRIED, including "Quick start's .NET checkbox is on by default too." |
| R-27 | "No service name anywhere… Every process names itself." Never reintroduce a service-name field or a host-wide name. | memory: default-all-no-names; ADR-002 #5 | CARRIED |
| R-28 | Tags are optional, "validated on the screen with the API's own rules, so nothing fails at deploy"; on a Linux host they go on the collector (an `insert` processor), never in the injector's `default_env.conf`. | memory: default-all-no-names | CARRIED |
| R-29 | Sampling is Default · Full · Head · Tail; Tail is shown disabled until a gateway tier exists. | memory: default-all-no-names | CARRIED |
| R-30 | Kubernetes: language is flagged per workload (or one language per namespace); "Don't propose namespace-wide multi-language annotations." | memory: default-all-no-names | CARRIED |
| R-31 | "Docker OTLP ports: Published on `127.0.0.1` by default; opened to the network only when the user chooses" | ADR-001 #10 | CARRIED |
| R-32 | "K8s cluster collector: Add a `k8s_cluster` collector (one replica, ClusterRole) to the K8s recipe" | ADR-001 #5 | CARRIED |

## 5. Vendor-agnostic guards

| # | Ruling | Source | Status |
|---|---|---|---|
| R-33 | Install-package guards "must be vendor-agnostic… Name the vendor from what is found… not from a hard-coded list." | memory: vendor-agnostic-guards | CARRIED |
| R-34 | A vendor profiler set machine-wide fails the .NET part loudly (exit 1, nothing changed, vendor named); no override flag. At service or pool level it is a per-scope skip. The app registers at service level, never machine-wide. | memory: vendor-agnostic-guards (MA 2026-11-30) | CARRIED |
| R-35 | An app with its own older OTel library is left alone (MA 2026-12-01: "Keep leaving them alone"). An unreadable app folder or service program "is left alone and named, never taken as clean." | memory: vendor-agnostic-guards | CARRIED |
| R-36 | Agents that inject without profiler environment variables are **not detected**, by MA's choice: "Record it as a known 'not detected' gap, never as covered." | memory: vendor-agnostic-guards | CARRIED as a stated gap |

## 6. Onboarding wizard rulings (W-01 – W-12)

| # | Ruling | Source | Status |
|---|---|---|---|
| R-37 | W-01 "Wizard, not product. Question-driven UI that outputs a recipe. No OPIP agent, no unified installer." | wizard §2 | CARRIED |
| R-38 | W-02 priority: "(1) Application path… (2) Kubernetes apps… (3) Host app injection" | wizard §2 | CARRIED |
| R-39 | W-03 "Cloud is OUT OF SCOPE for OPIP." | wizard §2 | **CHANGED (D7):** cloud-provider *sources* stay out; cloud object storage as an *output* of the Logstash lever is in |
| R-40 | W-04 "'Opinion' means install METHOD, not agent version. Default to one install method per runtime and show the others as collapsed options, each with a one-line 'choose this when'. The output leads with the default." | wizard §2 | CARRIED |
| R-41 | W-05 "Java on a standalone Linux host defaults to the OTel Injector, host-wide" | wizard §2 | CARRIED |
| R-42 | W-06 "Host-wide injection is the default… three required safeguards: pre-filled excludes, a dry run, and a one-line rollback" | wizard §2 | CARRIED |
| R-43 | W-07 ".NET on Windows uses a PowerShell script built on the official module." | wizard §2 | CARRIED |
| R-44 | W-08 "Standalone processes on VMs/bare metal are the host target… Standalone Docker is a low-priority follow-on, not excluded." | wizard §2 | CARRIED |
| R-45 | W-09 "No version in any path the app references. Versioned install directories plus a `current` symlink. Upgrade by laying the new version beside the old and swapping the link. Keep n-1/n-2 (default n-2) for fallback. Applies to every binary installed: agents, the Injector library, and the collector" | wizard §2 | CARRIED |
| R-46 | W-10 — see R-06 | wizard §2 | CARRIED |
| R-47 | W-11 "Opinions are versioned, dated DATA, not hard-coded UI. Changing an opinion is a data change with a date." | wizard §2 | CARRIED |
| R-48 | W-12 "Testing is batched into the pass that tests the wizard UI and the scripts it generates… This does not relax PROVEN-before-done for what ships." | wizard §2 | CARRIED. (The merge plan listed W-01–W-11 and missed W-12.) |
| R-48a | "Every generated artifact is **validated against the real component**, as Phase 4 already does for collector config." | wizard §2 "Existing OPIP rules that apply unchanged" | CARRIED (the real harnesses, R-09e) |
| R-48b | "**Never embed a credential** in a generated artifact; use `${env:…}` only (the `ELASTIC_OTLP_APIKEY` precedent)." | wizard §2 "Existing OPIP rules" | CHANGED by ADR-002: the install **package** carries its ingest key (R-18). Inside it the rule still holds: generated collector config reads `api_key: ${env:ELASTIC_API_KEY}` and the script writes the key once to an env file under `umask 027` (corpus `quickstart/linux/default/`) |
| R-48c | "Failure renders as data… Never render a reachability or auth failure, or partial coverage, as 'no data' or as complete. No data is UNKNOWN, never 'no apps'." | wizard §2 "Existing OPIP rules" (Phase 5 D-10, D-12) | CARRIED with R-53 |
| R-48d | "**Tie-breaker for defaults:** prefer **no edit to anything the customer maintains** (env on the service over editing start scripts or code). That is what makes onboarding feel like OneAgent." | wizard §5 | CARRIED |
| R-48e | The install and upgrade principles (§6) and host-step facts (§7) carry **as a block**, by reference, not row by row: why the Injector is the Java default (it follows change; it "skips injection and logs an error" when the agent jar is missing, so the app starts uninstrumented), upgrade = new versioned directory + `ln -sfn`, rollback = repoint the link and restart, retention prunes past n-2, running processes keep the agent they started with; and for Windows .NET: "By default, verification needs the GitHub CLI… or make `-SkipReleaseVerification` an explicit, logged choice. Never a silent default", and "Windows services must be re-registered after an update." Also: "The dry run must detect existing `-javaagent` flags (start scripts, service env, `JAVA_TOOL_OPTIONS`) and offer to remove them" (the Injector appends), and "An untested rollback is not a rollback." | wizard §6, §7, §12 | CARRIED; the generated scripts that implement them are pinned by the corpus (`shared/`, `quickstart/*`) |
| R-48f | The Kubernetes apps path (§8) carries as a block, as the checklist the K8s recipe must cover: annotation per language and its pod-vs-namespace trade-off; `Instrumentation` contents; "**Pods must be restarted after annotating.** This is the most common 'nothing happened'"; container-names for multi-container pods; musl variants; Go's extra privileges; "The admission webhook needs cert-manager (or equivalent). Without it, injection silently doesn't happen"; verification by pod inspection, then an ES arrival query | wizard §8 (headed "⚠️ all UNVERIFIED except where marked") | CARRIED with its UNVERIFIED marks; what OPIP proved is what the K8s harness (44/44) and the corpus `quickstart/k8s` pin |

## 7. Getting started (backend setup)

| # | Ruling | Source | Status |
|---|---|---|---|
| R-49 | "Rules OPIP creates: Created without actions; nothing is sent until the user adds a connector" | ADR-001 #7 | CARRIED |
| R-50 | "Collector self-telemetry: Pushed to Elasticsearch by default (`collectortelemetry`, with the collector id); the local pull stays" | ADR-001 #6 | CARRIED |
| R-51 | Backend setup work (content packs, alerts, dashboards) is "core, not polish." | memory: no-target-access | CARRIED |
| R-52 | Stage 3 identity: `opip.collector.id` "via a resource processor outside the byte meters; Stage 3 scoped to it" | ADR-001 #13 | CARRIED |

## 8. Honesty of state

| # | Ruling | Source | Status |
|---|---|---|---|
| R-53 | "Never render a reachability, auth, or config failure as emptiness… Every empty-state needs a matching failure-state." | SESSION-HANDOFF-2026-07-22 | CARRIED |
| R-54 | "An unconfirmed apply renders as **unknown**, never as success (D-10). Revert is an explicit user action…; no health-keyed automatic rollback" | REQUIREMENTS REQ-42 | CARRIED |
| R-55 | "It is fine that they lose it… but it is something to record as lost." In tooling, LOST is a fourth outcome beside PASS/FAIL/UNKNOWN, counted separately; in documents, every tier gets an explicit "what this gives up" block, and the losses "belong in the customer's runbook at the moment the tier is chosen." | memory: feedback-record-what-is-lost (MA 2026-08-19) | CARRIED (this file is its use) |

## 9. LLM, operations

| # | Ruling | Source | Status |
|---|---|---|---|
| R-56 | The Elastic AI Agent (Kibana Agent Builder) "is the **only LLM route considered consistent**." Other providers are not a basis for plans, verification or defaults. Why: "the agent reuses the ES connection (no BYO LLM key — the top early-adoption blocker)". | memory: elastic-agent-default (MA 2026-11-16) | CARRIED; LogstashUI's `AI/` app is the home |
| R-57 | "Never delete and recreate deployed resources." Update in place or create a versioned resource alongside. | merge plan § Rulings; MA global rule | CARRIED |
| R-58 | "One Elastic connection. Data & volume reads only `*.otel-*` streams" | ADR-003 #5 | CARRIED; the connection is LogstashUI's Connections (merge plan, phase 1). What is lost with it, per ADR-003: "Non-OTel data (Beats, Elastic Agent integrations, APM-intake `traces-apm-*`) leaves OPIP's views" |
| R-59 | "The Collector screen splits. Views read from Elastic go to Data & volume; probe-based views (Prometheus, the `/tmp` inspector, live capture, the collector-connection drawer) go under Existing → **Lab collector**, marked lab only" | ADR-003 #4 | CHANGED: the **lab-only marking** carries with R-16; the screen split itself is OPIP navigation and goes with L-10 (where views live in LogstashUI follows D1) |
| R-60 | "Load a file" takes collector YAML only; Fleet agent-policy exports are not read "until an SE asks" | ADR-003 #6 | CARRIED |
| R-61 | REQ-41 closed with its limits accepted: "Fleet-managed Elastic Agents report UNKNOWN ('a Fleet agent policy is not collector config') — drift is unsupported there" | REQUIREMENTS REQ-41 | CARRIED (phase 6) The other limit accepted at close: "the `.fleet-agents` read needs a key with `allow_restricted_indices`, tried only with a superuser key", which R-22 (refuse superuser-class) does not allow |
| R-61a | "The collector's own reported state is the source of truth — OPIP holds no competing intent to reconcile." | REQUIREMENTS REQ-41 | CARRIED |
| R-62 | Volume measurement facts, carried as a block for phase 4a: "**ES store size is NOT ingest volume.** Post-compression, post-indexing, includes index overhead, truncated by ILM. Never use `getStreamBreakdown`/`getDataStreamStats` byte figures as a volume proxy." "**`before − after` is NOT 'bytes saved'** unless the meters bracket *only* the filter." Meters are told apart by `otel_scope_otelcol_component_id`, "not a `processor` label"; "`otel_scope_otelcol_signal` gives per-signal breakdown free"; all `otelcol_ratelimit_*` metrics are "`[Development]` stability"; the meter reads "~1.55% below wire" (decoded payload, not framing) | SESSION-HANDOFF-2026-07-22 §5 | CARRIED |

## 9a. Feature requirements: where each OPIP REQ goes

Features are ported, not re-ruled; the golden corpus is their contract where it covers them.

| OPIP REQ | Port phase (merge plan) | Note |
|---|---|---|
| REQ-01, 02, 06 (signals, volume, self-metrics) | 4a | Byte meters needed the 0.2 fix (`without_scope_info: false`), landed in OPIP #30 |
| REQ-03, 05 (cardinality flags, recommended action) | 4a | |
| REQ-04 (attribute names, example values, semconv metadata) | — | Example values go with L-06; semconv metadata is L-08 |
| REQ-07, 09, 10, 34 (backend correlation, guided diagnosis, AI suggestions, config-aware troubleshooting) | 6 | Evidence bundle asserted; LLM output not (L-13); R-56 |
| REQ-08, 23 (misconfig detection, linting) | 4a / 5 | MC-01–13 pinned by the corpus (`misconfig/*`) |
| REQ-14, 15 (collector and ES connections) | 1 / 4a | Collector reach is lab-only (R-16) |
| REQ-20, 21, 22, 24 (config generator, deployment models, YAML export, diff before apply) | 5 | Corpus `config-builder` |
| REQ-30, 35 (filter builder between paired `ratelimitprocessor`s; in-pipeline byte measurement) | 4a | R-05 |
| REQ-31, 32, 33 (source grouping, sender page, sender classification) | 4a | REQ-33's Gemini fallback is lost (L-04); REQ-32's "separate read-capable API key" yields to R-22 (one backend key); REQ-32's scan cache ("cached in `opip-senders-v1` index to avoid repeated LLM calls") carries, but where it lives is app state under D6 (Django DB), not a new ES index |
| REQ-40, 41, 42 (delivery, running config, confirm + revert) | 6 | C-01 for Fleet; R-54, R-61 |
| REQ-60–64 (wizard, host scripts, safeguards, K8s recipes, arrival verification) | 2 / 3 | Corpus `quickstart/*`, `custom-setup` |

## 10. Lost, deliberately

| # | What | Source | Why it does not carry |
|---|---|---|---|
| L-01 | REQ-12 "Elasticsearch as the only persistence layer (no SQLite, no PostgreSQL)" | REQUIREMENTS; D6 | App state uses LogstashUI's Django database; telemetry and arrival readback stay in Elasticsearch |
| L-02 | REQ-11 "Local web app — runs on user's machine… no cloud dependency" | REQUIREMENTS | LogstashUI's own deployment model replaces it |
| L-03 | REQ-13 "Node.js/TypeScript backend + React/TypeScript frontend" | REQUIREMENTS | Native Django rewrite (merge plan § Decided) |
| L-04 | OPIP's LLM providers other than the Elastic AI Agent, and REQ-33's "Gemini LLM classification as fallback" | `llm.ts`; REQUIREMENTS REQ-33 | R-56. Sender classification keeps its heuristics; the Gemini fallback is lost |
| L-05 | OPIP's auth token store, `crypto`, `settings`, `modelDeprecations` | merge plan inventory | Django auth and `Common/encryption.py` |
| L-06 | `fileInspector` attribute explorer (REQ-04's example values) | merge plan inventory | "DROP, probably: Discover/Streams cover field exploration." **Not yet confirmed by MA** |
| L-07 | The `app/` prototype and the OpAMP control-plane framing (original REQ-40–42) | merge plan inventory; REQUIREMENTS "Superseded text" | Dead since 2026-07-29 |
| L-08 | The semantic-conventions lookup (REQ-04's semconv metadata) | ADR-001 #12 | Removed in OPIP 2026-11-18 |
| L-09 | ADR-001 #15 amd64 proof "never on PRs" | ADR-001 #15 | Superseded by D5: all three real harnesses run on PRs that touch the OTel app |
| L-10 | ADR-003's routes (`/new`, `/existing/*`) and OPIP's navigation shell | ADR-003 | LogstashUI's navigation; the URL prefix is an open ADR-0001 question. The *split* (set up new vs work with existing) is not ruled for LogstashUI |
| L-11 | ADR-002 #6 (old key in OPIP's git history) | ADR-002 #6 | Specific to the OPIP repository |
| L-12 | The custom `opip-troubleshooter` Agent Builder agent | ADR-001 #18 | Dropped in OPIP; never existed on a cluster |
| L-13 | Copilot LLM output as a tested contract | merge plan phase 6 | Only the evidence bundle is asserted; LLM output never was |
| L-14 | OPIP's locked canvas `@xyflow/react` | CLAUDE.md Locked decisions | D3: PipelineManager's graph editor by default |
| L-15 | ADR-001 #2 (1-day trial key), #3 (promotion to long-lived keys), #8 (getting started "runs after promotion, with a key that has them") | ADR-001; superseded by ADR-002 #2 and R-22 | Already superseded in OPIP; no promotion step exists (R-12) |
| L-15a | ADR-001 #9 "Keep the host-wide default plus per-unit `JAVA_TOOL_OPTIONS` drop-ins" | ADR-001 #9; superseded by ADR-002 #5 | "No host-wide `OTEL_SERVICE_NAME`. Each JVM names itself" (R-27) |
| L-16 | ADR-003 #2: the per-application question flow ("Its framework, sampling and custom-method answers never changed the output") | ADR-003 #2 | Lost in OPIP when the wizard folded into New; Custom setup (R-09) is what remains |
| L-17 | ADR-003 #3: Config Builder as a top-level entry | ADR-003 #3 | Lost in OPIP; where it lives in LogstashUI is phase 5's design spike |
| L-18 | ADR-001 #16 Fleet distribution test (parked) | ADR-001 #16 | Replaced by D4's Fleet half, phase 6 (C-01) |
| L-19 | "MA is handing OPIP to the Elastic product team." | ADR-002 § Model; memory `project-opip-purpose-and-audience` (2026-11-18) | "This replaces the earlier plan to hand OPIP to Elastic product" (merge plan § Decided) |
| L-20 | ADR-001 #1 "one quick start in front of both wizards, which stay for advanced use" | ADR-001 #1 | Superseded in OPIP: ADR-003 #2 folded the wizard into New, and Custom setup (R-09) replaced the second wizard |
| L-21 | OPIP-internal build orders: ADR-001 § Consequences (the build queue "in priority order"), ADR-003 § Consequences "Order of work" and "Hand-offs" | ADR-001, ADR-003 | Sequencing of OPIP's own build, all of it done or superseded; the merge plan's phases replace it |
| L-22 | `elastic.ts` (1054 lines) and `kibana.ts` as modules | merge plan inventory: "**MERGE**, don't port… `Common/elastic_utils.py`; drop what duplicates it" | Their behaviour carries through R-22–R-25 and R-58; the modules do not. What duplicates `Common/elastic_utils.py` is dropped |
| L-23 | REQ-32's "separate read-capable API key" for the sender page | REQUIREMENTS REQ-32 | R-22: one backend key; the sender page reads with it |

## 11. Conflicts MA must rule on

| # | Conflict | Sources |
|---|---|---|
| C-01 | **Fleet delivery.** REQ-40 (amended 2026-08-09) says "a Fleet policy cannot carry hand-written collector YAML… EDOT-inside-Agent is out of scope for REQ-40". D4 plans "a Fleet `otelcol` package policy through the public API" later. These are consistent only if an `otelcol` input can carry OPIP's generated collector config, which nothing has shown. Phase 6 must prove it or D4's Fleet half is lost | REQUIREMENTS REQ-40; merge plan D4 |
| C-02 | **LogstashUI's own scope.** Its `CONTRIBUTING.md` puts "technologies other than Logstash" out of scope, and R-10–R-19 are collector work with no Logstash in the path | ADR-0001 draft §1 (OPIP `.planning/LOGSTASHUI-ADR-0001-otel-app-DRAFT-2026-12-15.md`) |
| C-03 | **Reading Fleet agents' effective config.** REQ-41 accepted that "the `.fleet-agents` read needs a key with `allow_restricted_indices`, tried only with a superuser key"; R-22 refuses superuser-class keys. Phase 6 must find a narrower privilege that works, or reading a Fleet agent's running config is lost | REQUIREMENTS REQ-41; memory: one-backend-key |
