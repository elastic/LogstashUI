# Phase 01 Corpus Replay Report: 14-Day Mixed OTel Corpus (FPR-01, FPR-03, PRIV-01)

**Window:** `2026-12-07T16:56:40.722315Z` to `2026-12-21T16:56:40.722315Z` (14 days, `logs-generic.otel-*`)  
**Summary Artifact:** `tests/PipelineManager/data/decision_layer_corpus_summary.json` (counts and service names only; zero message or template text)

## 1. Boundedness Verdict

**BOUNDED: YES.**  
Across **29,665,099** time-ordered OTel records covering **19** services and all three body kinds (`text`, `empty`, and `structured`), the full universal fingerprint key (`source_identity|fieldset_hash|template_key@vN`) plateaued at **922** unique fingerprints (`Heaps' slope = 0.0491` over the second half of the stream, `events >= 14.8M`). Neither `source_identity` nor `fieldset_hash` caused unbounded cardinality growth: across the final `14.67M` events (`15.0M -> 29.67M`), total unique full keys grew by only **35** (`887 -> 922`), and the held-out final 20% tail (`5,933,020` events) achieved a **99.9962%** full-key hit rate.

## 2. Export Completeness & Body-Kind Breakdown

| Metric | Value | Notes |
|---|---:|---|
| Cluster `_count` for window | 29,665,099 | Independent read-only `_count` verification |
| Exported records | 29,665,099 | 168 time slices, 0 count mismatches |
| Replayed records | 29,665,099 | Streamed in `@timestamp` order |
| Services discovered | 19 | Composite aggregation (no size cutoff) |
| `body_kind = text` | 14,651,147 (49.39%) | Text bodies masked + Drain-clustered |
| `body_kind = empty` | 14,398,305 (48.54%) | Structural fallback keys (`FPR-03`), previously skipped in Spike 001 |
| `body_kind = structured` | 615,647 (2.08%) | Structural key-shape keys (`FPR-03`), previously skipped in Spike 001 |

**Services (19):** `accounting` (137,233), `ad` (475,687), `cart` (9,099,004), `checkout` (1,511,624), `currency` (1,166,552), `email` (68,664), `flagd` (1,458,679), `fraud-detection` (131,051), `frontend` (646), `frontend-proxy` (2,747,958), `kafka` (1,848,466), `load-generator` (2,118,942), `payment` (274,064), `product-catalog` (5,268,856), `product-reviews` (2,053,532), `quote` (343,306), `rca-v10-controller` (30), `recommendation` (412,666), `shipping` (548,139).

## 3. Fingerprint Growth Curve Over Time (100k Buckets)

| Cumulative Events | `template_only` | `template_plus_source` | `fieldset_only` | `source_plus_fieldset` | `unique_full_fps` | New Full FPs in 100k Bucket |
|---:|---:|---:|---:|---:|---:|---:|
| 100,000 | 200 | 203 | 79 | 89 | 380 | 380 |
| 500,000 | 210 | 213 | 79 | 89 | 392 | 8 |
| 1,000,000 | 210 | 213 | 79 | 89 | 393 | 0 |
| 2,000,000 | 278 | 281 | 88 | 99 | 469 | 7 |
| 5,000,000 | 283 | 286 | 91 | 102 | 476 | 0 |
| 8,000,000 | 415 | 418 | 96 | 107 | 615 | 2 |
| 10,000,000 | 416 | 419 | 96 | 107 | 616 | 0 |
| 12,000,000 | 514 | 517 | 118 | 130 | 879 | 0 |
| 15,000,000 | 518 | 521 | 120 | 132 | 887 | 0 |
| 20,000,000 | 521 | 524 | 120 | 132 | 906 | 0 |
| 25,000,000 | 524 | 527 | 120 | 132 | 914 | 0 |
| 29,600,000 | 528 | 532 | 122 | 135 | 922 | 1 |
| 29,665,099 | 528 | 532 | 122 | 135 | 922 | 0 |

- **Heaps' slope (`full_key_all`):** `0.2787` (driven by discrete onboarding/chaos step shifts at ~1.5M, ~8M, and ~11.5M events)
- **Heaps' slope (`full_key_second_half`):** `0.0491`
- **Heaps' slope (`template_only_second_half`):** `0.0312`

## 4. Key-Part Contribution & Hit Rates

| Key Granularity | Unique Keys | Post-Warmup Hit Rate (24h+, 27,544,997 events) | Held-Out Tail Hit Rate (Final 20%, 5,933,020 events) |
|---|---:|---:|---:|
| `template_only` | 528 | 99.9946% | 99.9995% |
| `template_plus_source` | 532 (+4) | — | 99.9963% |
| `fieldset_only` | 122 | — | — |
| `source_plus_fieldset` | 135 | — | — |
| **Full key (`source_identity \| fieldset_hash \| template_key@vN`)** | **922 (+390 over `template_plus_source`)** | **99.9850%** | **99.9962%** |

Adding `source_identity` adds only `+4` combinations over `template_only` (templates are largely service-disjoint). Adding `fieldset_hash` adds `+390` combinations (primarily cross-product of `122` schema variants across log/empty/structured shapes), yet total full-key cardinality remains `922` and hit rate stays **99.9850%** post-warmup and **99.9962%** on the final 20% tail.

## 5. Widening (`R10`) vs. Spike 001

| Metric | Phase 1 Production Replay (29.67M mixed, 24h releases) | Spike 001 Part 5 (14.65M text-only, 1h releases) | Why They Differ |
|---|---:|---:|---|
| Raw template widening transitions | 199 | 227 | Production `replay` uses `24h` release cadence (`frozen_matcher` updates daily vs hourly, so multiple misses cluster before snapshot swap) and covers structural fallback shapes (which do not widen in Drain). |
| Distinct-window widening events (`R10`) | 154 | — | `widening.py` deduplicates multiple transitions of the same `(fingerprint_base, window_id)` per `R10`. |
| Auto-carried widenings (`<= 0.25` delta, `min_support` met) | 69 | — | Safe token-level generalizations carried forward automatically under `widening.py`. |
| Forced re-decisions | 130 | — | Widenings exceeding delta/support safety threshold force version bump + operator re-decision (`templates_awaiting_approval = 57`). |

## 6. Scrubbing (`PRIV-01`) Counts

| Metric | Count |
|---|---:|
| Raw Drain clusters | 432 |
| Kept templates (`min_support = 2`) | 419 |
| Withheld singletons | 13 |
| Promoted literal tokens | 3 (`high_entropy`: 3) |
| Empty-token violations (`validate_non_empty_tokens`) | 0 |
| Scrubber idempotence: classifier re-run on its own output (`scrubber_idempotence_classifier_rerun_hits`) | 0 (by construction; not PII-absence evidence) |

**What the `0` does and does not mean:** `scrubber_idempotence_classifier_rerun_hits` (formerly `detected_pii_literals_remaining`, still emitted as a legacy alias) re-runs `scrubber.classify_literal_pii` over the output of the same scrubber, so it is `0` by construction. It shows the scrub pass is idempotent; it is **not** independent evidence that no PII/secret survives. No independent PII measurement was made in this replay. The detectors cover `email`, `ip_literal`, `luhn_pan`, `secret_prefix`, `secret_kv`, `high_entropy` and do not detect free-text names, addresses or domain-specific identifiers.

**Classifier hardening (review finding I4, measured 2026-12-21):** the classifier previously let through 3-part JWTs, `key=value` secrets for most secret-named keys, `key=IP[:port]`, bracketed/bare IPv6, `user@localhost` and `user%40host`, 32-char digit-free random strings and 32+ hex digests. These are now classified (covered by unit tests with synthetic probes). Measured over all template tokens, before vs after the change: the 14-day bundle (419 templates, 10,011 tokens, 2,285 unique) had 0 classified tokens before and 0 after (0 newly caught, 0 false positives, 0 empty-token violations); the 431 spike-002 templates (9,539 tokens, 2,034 unique) had 4 before and 4 after (0 newly caught, 0 new false positives). Zero newly caught means the shipped bundles contained no instance of the newly covered shapes (they are already scrubbed output), so this is a no-regression result, not a detection-rate result. The new long-alphanumeric rule (>=32 chars, digit-free, entropy >=4.4 bits/char) is not exercised by either corpus (no such tokens present); its false-positive margin rests on synthetic CamelCase identifiers (3.9-4.1 bits/char).

## 7. JRuby Parity Sample (`snapshot_route.rb` in Logstash 9.5.2)

- **Stratified reservoir sample:** `741` events across all **19** services and all **3** body kinds (`text: 400`, `empty: 316`, `structured: 25`), `engine_id = 06d9b7e3c0e5`.
- **Python vs. JRuby mismatches:** **0 / 741** (`source_identity`, `fieldset_hash`, `template_key`, `[@metadata][fp]`, and winning `flow` matched identically).

## 8. Known Limits

1. **ES-Stored Shape vs. Logstash Ingress Shape (`RECEIVER-INTERFACE-0.5.md` Q3):** These exported records reflect the Elasticsearch-stored document shape (`logs-generic.otel-*` after ES ingest/mapping). The live Logstash hot-path filter sees the receiver-emitted event shape before Elasticsearch storage; receiver-level schema variance remains to be verified under Phase 5 (`H5` / `Q8`) cross-input parity.
2. **Workload Diversity:** The lab OTel demo generates synthetic traffic (load-generator plus chaos flags). While all 19 services and 50.61% non-text records were tested in real `@timestamp` order, real customer estates may exhibit higher ad-hoc field churn (`fieldset_hash` growth) and require source-level fallback policies (`Phase 5`).
