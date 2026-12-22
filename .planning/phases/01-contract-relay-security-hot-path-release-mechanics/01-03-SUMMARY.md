---
phase: 01-contract-relay-security-hot-path-release-mechanics
plan: 03
subsystem: release-signing-and-agent-relay
tags: [ed25519, signing, release-seq, key-pinning, anti-rollback, logstash-agent, port-9500-e2e]

# Dependency graph
requires:
  - phase: 01-contract-relay-security-hot-path-release-mechanics
    plan: 01
    provides: "bundle_compiler.py and release file contract"
  - phase: 01-contract-relay-security-hot-path-release-mechanics
    plan: 02
    provides: "snapshot_route.rb, actions.rb, pipeline_render.py, and conformance.py"
provides:
  - "Ed25519 release signing with encrypted private key at rest (bundle_signer.py)"
  - "Monotonic conditional-UPDATE release store with D-05 second-scan guard, atomic tarball writes, rollback re-signing, and non-blocking poke (release_store.py)"
  - "Authenticated release download endpoint, check-in key delivery & mismatch tracking, and live/pending/failed status persistence"
  - "LogstashAgent verification, key pinning, monotonic anti-replay watermark, atomic current symlink activation + fallback, and engine deferral"
  - "Live port-9500 E2E and adversarial security test suite with real agent + Django LiveServer + Logstash 9.5.2 container"
affects: [phase-2-no-model-floor, phase-4-eis-classification, phase-5-flood-protection]

actuals:
  tasks: 3
  commits: 1
  plan_head_before: 412778e4abf2ad34e51d2784ad7397f2973fec06
  plan_head_after: d2e99f5169881ae2c0eb3ab3ae5ac0dad567d917
  agent_repo: "../LogstashAgent-decision-layer"
  agent_branch: "feat/decision-release-relay"
  agent_commits:
    - "c9985e68665f10550f10d4605ad97c99fee3cea9"
    - "3c76959563b10ed7b294fde384945670cfac9aa0"

# Tech tracking
tech-stack:
  added: []
  patterns:
    - "Ed25519 signing over exact manifest.json bytes with private key encrypted via Common.encryption.encrypt_credential"
    - "Conditional-UPDATE monotonic release_seq allocator with transient SQLite lock retry"
    - "First-contact signing-key pinning via enrollment + encrypted check-in channel; mismatch flagged without adopting new key"
    - "Pre-activation tarfile safety: member path/symlink/hardlink/size/count limits, SHA-256 verification, and atomic staging before current symlink swap"
    - "Engine-availability deferral: agent writes decision_pipe.conf only after engine/<engine_id>/ exists and holds revision_number until applied"

key-files:
  created:
    - src/logstashui/PipelineManager/decision_layer/bundle_signer.py
    - src/logstashui/PipelineManager/decision_layer/release_store.py
    - src/logstashui/PipelineManager/migrations/0036_decision_release_state.py
    - tests/PipelineManager/unit/test_decision_release_publish.py
    - tests/PipelineManager/unit/test_decision_release_e2e.py
  modified:
    - src/logstashui/PipelineManager/models.py
    - src/logstashui/PipelineManager/artifacts.py
    - src/logstashui/PipelineManager/agent_api.py
    - src/logstashui/PipelineManager/agent_client.py
    - src/logstashui/PipelineManager/urls.py
    - src/logstashui/LogstashUI/settings.py
    - tests/PipelineManager/unit/test_agent_api.py

agent-files-modified:
  - ../LogstashAgent-decision-layer/src/logstashagent/decision_bundle.py
  - ../LogstashAgent-decision-layer/src/logstashagent/controller.py
  - ../LogstashAgent-decision-layer/src/logstashagent/enrollment.py
  - ../LogstashAgent-decision-layer/src/logstashagent/main.py
  - ../LogstashAgent-decision-layer/src/logstashagent/tls_server.py
  - ../LogstashAgent-decision-layer/tests/test_decision_bundle.py
  - ../LogstashAgent-decision-layer/tests/test_upgrade_cli_flags.py

key-decisions:
  - "Added _retry_db_write() in release_store.py around DecisionRelease creation and state digest updates so 6-thread concurrent SQLite publishes do not fail on transient table locks while preserving conditional-UPDATE sequence monotonicity."
  - "Used migration 0036_decision_release_state.py (matching latest existing migration 0035)."
  - "IDNA-encoded non-ASCII DNS SAN hostnames in LogstashAgent tls_server._default_sans() so macOS Unicode hostnames enroll cleanly in live tests."

patterns-established:
  - "Archive route: /ConnectionManager/DecisionRelease/<connection_id>/<release_seq>/<digest8>/ (authenticated, path-traversal safe)"
  - "Agent poke endpoint: POST /_logstash/decision-release/poke (authenticated inbound API key, single-flight sync)"

requirements-completed: [SEC-01, SEC-02]

coverage:
  - id: E1
    description: "LogstashUI signs releases with Ed25519 (encrypted key at rest), enforces monotonic release_seq under 6 concurrent publishes, re-signs rollbacks with higher seq, enforces D-05 second-scan refusal, and authenticates release downloads + check-in key delivery."
    requirement: SEC-01
    verification:
      - kind: unit
        ref: "tests/PipelineManager/unit/test_decision_release_publish.py"
        status: pass
      - kind: unit
        ref: "tests/PipelineManager/unit/test_agent_api.py"
        status: pass
    human_judgment: false
  - id: E2
    description: "LogstashAgent verifies Ed25519 signatures, pins first signing key (refusing later key changes unless re-enrolled), enforces monotonic anti-replay watermark across fallbacks, safely extracts archives, swaps current atomically with crash recovery, prunes beyond current + 2 prior releases, and defers pipelines until engine_id is installed."
    requirement: SEC-02
    verification:
      - kind: unit
        ref: "../LogstashAgent-decision-layer/tests/test_decision_bundle.py"
        status: pass
      - kind: unit
        ref: "../LogstashAgent-decision-layer/tests/test_api_auth.py"
        status: pass
    human_judgment: false
  - id: E3
    description: "Live port-9500 E2E across Django LiveServer, real LogstashAgent process, and Logstash 9.5.2 container verifies happy path (<1s poke-to-live), revocation, sink addition + script change in same check-in cycle, no-release holding, all HTTP/archive/tamper/forgery/replay/key-rotation attacks, conformance failure fallback, and missing-sink pending reporting."
    requirement: SEC-01
    verification:
      - kind: integration
        ref: "tests/PipelineManager/unit/test_decision_release_e2e.py#test_decision_release_end_to_end_with_live_agent_and_logstash"
        status: pass
    human_judgment: false

# Metrics
duration: 60min
completed: 2026-12-21
status: complete
---

# Phase 01 Plan 03: Ed25519 Release Signing, Agent Relay & Adversarial E2E Summary

**Delivered end-to-end Ed25519 release signing, encrypted key delivery and pinning, monotonic anti-replay verification, atomic agent relay with engine deferral, and live port-9500 adversarial E2E proof across `LogstashUI-otel` and `LogstashAgent-decision-layer`.**

## Performance

- **Duration:** ~60 min
- **Completed:** 2026-12-21
- **Poke-to-live latency (`D-08`):** `0.2750 s` (`275.0 ms` in final full run; range `0.1664 s`–`0.3272 s` across runs, `< 1.0 s` target)

## Accomplishments
- **LogstashUI Signing & Release Store (`LogstashUI-otel`, commit `d2e99f5`):**
  - `bundle_signer.py`: Ed25519 keypair generation with `Common.encryption.encrypt_credential` storage, raw `manifest.json` signing, and atomic `DecisionReleaseState` singleton creation.
  - `release_store.py`: conditional-UPDATE monotonic `release_seq` allocation under concurrent publishes, D-05 second-scan refusal of literal credentials/forbidden fanout, deterministic `.part` + `fsync` + `os.replace` tarball creation, rollback re-signing with a higher seq, and non-blocking release pokes.
  - `artifacts.py`, `agent_api.py`, `agent_client.py`, `urls.py`, `settings.py`, `models.py`, `0036_decision_release_state.py`: authenticated `DecisionRelease` download endpoint, encrypted signing-key delivery on unpinned check-in, mismatch tracking, and `live`/`pending`/`failed`/`no_release` status persistence.
- **LogstashAgent Relay & Verification (`../LogstashAgent-decision-layer`, branch `feat/decision-release-relay`, commits `c9985e6`, `3c76959`):**
  - `decision_bundle.py`: first-contact key pinning via enrollment and encrypted check-in channel, persistent monotonic anti-replay watermark (never lowered on fallback, cleared only on re-enrollment), strict tarfile validation (path traversal, symlink/hardlink rejection, size/member/unpacked limits, SHA-256 verification, `engine_id` consistency), atomic engine install + `current` symlink activation with crash recovery, status reconciliation + revert on `failed`, pruning to `current` + 2 prior releases, and `decision_pipe` deferral until required `engine_id` is installed.
- **Live Port-9500 E2E & Adversarial Suite (`test_decision_release_e2e.py`):**
  - Verified against a live Django `LiveServer`, real `LogstashAgent-decision-layer` FastAPI process on a real TCP port, and real `logstash:9.5.2` container: no-release holding, `275.0 ms` poke-to-live happy path, fingerprint revocation, sink addition + engine script change in the same check-in cycle, unauthenticated/wrong-key/traversal/symlink/flipped-byte/wrong-key-sig/key-rotation/replay/concurrent-poke attacks, conformance-failure fallback, and missing-sink `pending` reporting.

## Separate Repository State (`LogstashAgent-decision-layer`)
- **Path:** `../LogstashAgent-decision-layer`
- **Branch:** `feat/decision-release-relay` (ancestor of `21eb66534a1d1b0bde5708c4aa51b740599885eb` verified, unpushed)
- **Commits:**
  - `c9985e68665f10550f10d4605ad97c99fee3cea9` — `fix(tls,test): idna-encode non-ascii SAN hostnames and support py3.12 help prog`
  - `3c76959563b10ed7b294fde384945670cfac9aa0` — `feat(01-03): implement signed decision-layer release relay and verification`

## Test & Mutation Verification Results
- `LogstashUI-otel`: `uv run pytest tests/PipelineManager/unit/test_decision_release_publish.py tests/PipelineManager/unit/test_agent_api.py tests/PipelineManager/unit/test_decision_release_e2e.py --no-cov -q` → **69 passed** in 59.47s.
- `LogstashAgent-decision-layer`:
  - `tests/test_decision_bundle.py` + `tests/test_api_auth.py` → **97 passed** in 0.47s.
  - Full agent suite (`pytest --no-cov -q`) → **1,190 passed**.
  - 12 single-check mutations on `decision_bundle.py` (archive size, member count, unpacked size, non-regular member, path traversal, SHA-256 digest, `engine_id`, Ed25519 signature, pinned-key enforcement, replay watermark, `current` revert on `failed`, engine deferral) each caused only its targeted test(s) to fail and passed upon restoration.

## Deviations from Plan
- Added `_retry_db_write` in `release_store.py` to handle SQLite `OperationalError` lock contention under 6-thread concurrent publishing tests while keeping conditional-UPDATE monotonicity intact.
- Fixed two pre-existing host/Python compatibility issues in `LogstashAgent-decision-layer` (`tls_server._default_sans()` IDNA encoding for macOS Unicode hostnames; `test_upgrade_cli_flags.py` Python 3.12 argparse `prog` string).

## Next Phase Readiness
- Signed release publishing, relay verification, key pinning, and live hot-swap feedback are verified end-to-end and ready for Phase 2 (`LogstashUI` UI authoring & holding-stream lifecycle).

---
*Phase: 01-contract-relay-security-hot-path-release-mechanics*
*Completed: 2026-12-21*

## Self-Check: PASSED

All `LogstashUI-otel` files are committed (`d2e99f5`), all `LogstashAgent-decision-layer` files are committed (`c9985e6`, `3c76959`) on `feat/decision-release-relay`, and all test suites (69 UI+E2E tests, 97 targeted agent tests, 1,190 full agent tests) pass.
