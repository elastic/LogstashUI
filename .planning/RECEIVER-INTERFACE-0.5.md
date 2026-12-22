---
title: "Phase 0.5: the Logstash OTel receiver's interface, questions for Aaron and the answers 4b needs"
date: 2026-12-16
status: QUESTIONS DRAFTED, not sent. MA sends them to Aaron; Claude writes the answers into the slots below, quoted, then into the phase 4b brief.
plan: OPIP .planning/MERGE-INTO-LOGSTASHUI-PLAN-2026-12-12.md, item 0.5 (proof: "the 4b brief names the receiver's config block and event shape, quoted from Aaron")
rulings: OTEL-RULINGS.md R-03, R-05, R-08, R-09c, R-48b
---

# Phase 0.5: the receiver's interface

## What is public (checked 2026-12-16)

There is **no public Logstash input for OTLP.**

- **Web search:** only OTLP *output* gems (`logstash-output-otlp` 0.4.1, `logstash-output-opentelemetry`) and Logstash's
  own OTLP metrics export for self-monitoring.
- **GitHub:** no repository matching a Logstash OTLP or OpenTelemetry input; no `elastic/logstash` PR in the latest 100
  that mentions OTel or OTLP.
- **Contingency only (D2):** Elastic's `logstashexporter` in `elastic/beats` handles logs only and is at development
  stability. It speaks the beats protocol to Logstash's `elastic_agent` input.

Everything below therefore has to come from Aaron.

## The message for MA to send

> Aaron — the OPIP onboarding work is moving into LogstashUI as an `OTel` app, and phase 4b puts Logstash in as an
> optional ingest layer: the collector sends to Logstash, and a generated pipeline sends high-value logs to Elastic and
> lower-value logs to S3. That rides on your OTel receiver, so before anyone writes the 4b brief I'd like your answers
> on these. Short answers are fine, and "not decided yet" is a useful answer too.
>
> 1. **Transport.** OTLP over gRPC, HTTP, or both? Default port(s)?
> 2. **Signals.** Logs only, or metrics and traces too? If it's logs only at first, is the rest planned?
> 3. **Event shape.** What does one OTel log record look like as a Logstash event? Is it kept OTel-native (resource
>    and scope attributes, `attributes.*`, `body`), or mapped to ECS? An example event would answer most of this.
> 4. **Back into Elasticsearch.** Can the high-value branch land in the OTel-native `logs-*.otel-*` data streams through
>    the `elasticsearch` output, so it looks the same as data sent straight from a collector? Anything the pipeline has
>    to set for that?
> 5. **Config block.** What does the input's config look like (option names, TLS, auth)? Which credential does the
>    collector present, and could it be the Elastic ingest API key the collector already carries, or does it need
>    something of its own?
> 6. **Backpressure.** When Logstash's queue is full, what does the receiver return (gRPC `RESOURCE_EXHAUSTED`,
>    HTTP 429/503), so the collector's retry and sending queue behave?
> 7. **Metrics.** Does it report events or bytes received, per pipeline, through the Logstash monitoring API?
> 8. **Release.** Does it ship bundled in a Logstash version, or as a plugin? Which is the first Logstash version that
>    will have it?
> 9. **Testing.** When could we get a build to test against (an image or a gem is fine), and is there a test or fixture
>    we should reuse?
> 10. **The beats route.** Does this replace the `logstashexporter` → `elastic_agent` route for OTel data, or do both
>     stay?

## Why each question is asked, and where the answer goes

| # | What 4b cannot decide without it | Ruling it touches | Answer (quoted from Aaron, dated) |
|---|---|---|---|
| 1 | The collector's exporter: `otlp` (gRPC) or `otlphttp`, and the port | — | |
| 2 | Whether 4b is logs-only. The first lever (lower-value logs to object storage) needs logs only; metrics and traces keep the native path | R-08 | |
| 3 | What the generated routing pipeline matches on (`[attributes][...]` or ECS fields), and what goes into S3 | R-08 | |
| 4 | Whether the high-value branch still meets "OTel only… the `elasticsearch` exporter with the OTel mapping". If Logstash cannot write OTel-native documents, Elastic's OTel dashboards and getting started break for data that went through Logstash | R-03 | |
| 5 | The receiver's config block (plan 0.5's proof), and whether a 4b package carries a second credential. Today a package carries exactly one ingest key | R-48b | |
| 6 | The collector's `retry_on_failure` and `sending_queue` settings in the generated export; whether data is lost or delayed under load | — | |
| 7 | How 4b shows volume. Native volume control measures bytes before and after the filter in the collector (`ratelimitprocessor`, `strategy: bytes`); the Logstash lever needs its own before/after figure | R-05 | |
| 8 | The minimum Logstash version LogstashAgent must run for 4b, and the release LogstashUI targets | — | |
| 9 | When 4b can start. The plan says 4b starts when a build can be tested | R-09c | |
| 10 | Whether the D2 contingency is still a contingency | R-09c | |

## Done when

Plan 0.5's proof is met when the 4b brief quotes Aaron's config block (question 5) and his example event (question 3).
Questions 1–4 and 8 block the brief. Questions 6, 7 and 9 can stay open until 4b's planning, as long as they are
recorded as open.
