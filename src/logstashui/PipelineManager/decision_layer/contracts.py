#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Declarative flow, sink, archive, and schema-profile contracts (D-01, D-02, D-09, D-15, D-17)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping

_SINK_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_ALLOWED_TRUST_TIERS = frozenset({"low", "standard", "medium", "high"})
_ALLOWED_ARCHIVE_MODES = frozenset({"redacted", "raw_vault"})
# A redact path the engine can always turn into valid Logstash field references: non-empty
# dot-separated segments with no brackets, or a well-formed bracketed reference.
_REDACT_DOTTED_RE = re.compile(r"[^.\[\]\s][^.\[\]]*(?:\.[^.\[\]\s][^.\[\]]*)*")
_REDACT_BRACKET_RE = re.compile(r"(?:\[[^\[\]]+\])+")
_FORBIDDEN_FANOUT_OPS = frozenset({"clone", "send_to"})

_SHARED_IGNORED_PREFIXES = [
    "@timestamp",
    "@version",
    "@metadata",
    "trace_id",
    "span_id",
    "trace.id",
    "span.id",
    "trace_flags",
    "host",
    "k8s.pod",
    "pod",
    "container.id",
    "agent",
    "cloud.instance",
    "process.pid",
]

DEFAULT_SCHEMA_PROFILES: dict[str, dict[str, Any]] = {
    "otel_native": {
        "detect_paths": ["resource.attributes", "body.text", "otel.scope.name", "scope.name"],
        "body_paths": ["body.text", "body", "message"],
        "structural_fields": [
            "event.name",
            "event.action",
            "log.logger",
            "otel.scope.name",
            "scope.name",
        ],
        "payload_roots": ["attributes"],
        "ignored_prefixes": list(_SHARED_IGNORED_PREFIXES),
        "service_name_paths": [
            "resource.attributes.service.name",
            "service.name",
            "attributes.service.name",
        ],
        "scope_name_paths": [
            "otel.scope.name",
            "scope.name",
            "instrumentation_scope.name",
            "event.dataset",
        ],
        "k8s_workload_paths": [
            "resource.attributes.k8s.deployment.name",
            "k8s.deployment.name",
            "resource.attributes.k8s.daemonset.name",
            "k8s.daemonset.name",
            "resource.attributes.k8s.statefulset.name",
            "k8s.statefulset.name",
            "kubernetes.deployment.name",
            "kubernetes.daemonset.name",
            "kubernetes.statefulset.name",
        ],
        "executable_paths": [
            "resource.attributes.process.executable.name",
            "process.executable.name",
            "syslog.appname",
            "process.name",
        ],
        "input_tag_paths": ["input_tag", "tags.0", "event.dataset"],
        "position_fields": [
            ["log.file.path", "log.offset"],
            ["attributes.log.file.path", "attributes.log.offset"],
            ["kafka.partition", "kafka.offset"],
            ["attributes.kafka.partition", "attributes.kafka.offset"],
        ],
    },
    "ecs_beats": {
        "detect_paths": ["event.dataset", "ecs.version", "message"],
        "body_paths": ["message", "body.text", "body"],
        "structural_fields": [
            "event.name",
            "event.action",
            "log.logger",
            "event.dataset",
        ],
        "payload_roots": ["labels", "fields", "custom"],
        "ignored_prefixes": list(_SHARED_IGNORED_PREFIXES),
        "service_name_paths": [
            "service.name",
            "resource.attributes.service.name",
        ],
        "scope_name_paths": [
            "event.dataset",
            "log.logger",
            "otel.scope.name",
        ],
        "k8s_workload_paths": [
            "kubernetes.deployment.name",
            "kubernetes.daemonset.name",
            "kubernetes.statefulset.name",
            "k8s.deployment.name",
        ],
        "executable_paths": [
            "process.executable",
            "process.name",
            "syslog.appname",
        ],
        "input_tag_paths": ["input_tag", "input.type", "tags.0", "event.dataset"],
        "position_fields": [
            ["log.file.path", "log.offset"],
            ["input.file.path", "log.offset"],
        ],
    },
    "syslog": {
        "detect_paths": ["syslog.appname", "syslog.facility", "syslog.severity"],
        "body_paths": ["message", "body.text", "body"],
        "structural_fields": [
            "event.name",
            "event.action",
            "syslog.appname",
            "process.name",
        ],
        "payload_roots": ["attributes", "syslog", "fields"],
        "ignored_prefixes": list(_SHARED_IGNORED_PREFIXES),
        "service_name_paths": [
            "service.name",
            "attributes.service.name",
        ],
        "scope_name_paths": [
            "syslog.facility",
            "event.dataset",
            "log.logger",
        ],
        "k8s_workload_paths": [
            "k8s.deployment.name",
            "kubernetes.deployment.name",
        ],
        "executable_paths": [
            "syslog.appname",
            "process.name",
            "process.executable.name",
        ],
        "input_tag_paths": ["input_tag", "tags.0"],
        "position_fields": [
            ["log.file.path", "log.offset"],
        ],
    },
}


def validate_object_storage_provider(
    provider: str | None, *, allow_reserved_gcs: bool = False
) -> str:
    """Validate R-08 object_storage provider union: s3 active, gcs reserved, azure rejected."""
    norm = (provider or "").strip().lower()
    if norm == "azure":
        raise ValueError("Object storage provider 'azure' is rejected under R-08")
    if norm == "gcs":
        if not allow_reserved_gcs:
            raise ValueError(
                "Object storage provider 'gcs' is reserved and requires allow_reserved_gcs=True"
            )
        return "gcs"
    if norm == "s3":
        return "s3"
    raise ValueError(f"Unsupported object_storage provider: {provider!r}")


def _validate_sink_id(sink_id: str) -> str:
    if not isinstance(sink_id, str) or not _SINK_ID_RE.match(sink_id):
        raise ValueError(
            f"Sink id {sink_id!r} must match ^[a-z][a-z0-9_]*$"
        )
    if sink_id == "holding":
        raise ValueError("Sink id 'holding' is reserved and cannot be defined as a sink")
    return sink_id


@dataclass(frozen=True)
class SinkDefinition:
    id: str
    kind: str
    provider: str | None = None
    vault: bool = False
    allow_reserved_gcs: bool = False
    config: Mapping[str, Any] = field(default_factory=dict, hash=False, compare=False)

    def __post_init__(self) -> None:
        _validate_sink_id(self.id)
        if not isinstance(self.config, Mapping):
            raise TypeError(f"Sink {self.id!r} config must be a mapping")
        object.__setattr__(self, "config", MappingProxyType(dict(self.config)))
        kind_norm = (self.kind or "").strip().lower()
        if kind_norm == "azure":
            raise ValueError("Object storage provider 'azure' is rejected under R-08")
        if kind_norm == "gcs":
            validate_object_storage_provider("gcs", allow_reserved_gcs=self.allow_reserved_gcs)
            object.__setattr__(self, "kind", "object_storage")
            object.__setattr__(self, "provider", "gcs")
            return
        if kind_norm == "elasticsearch":
            if self.vault:
                raise ValueError(f"Elasticsearch sink {self.id!r} cannot be marked vault=True")
            object.__setattr__(self, "kind", "elasticsearch")
            return
        if kind_norm in ("s3", "object_storage"):
            resolved_provider = validate_object_storage_provider(
                self.provider or ("s3" if kind_norm == "s3" else None),
                allow_reserved_gcs=self.allow_reserved_gcs,
            )
            object.__setattr__(self, "kind", kind_norm)
            object.__setattr__(self, "provider", resolved_provider)
            return
        raise ValueError(f"Unsupported sink kind {self.kind!r} for sink {self.id!r}")

    @property
    def is_archive(self) -> bool:
        return self.kind in ("s3", "object_storage")


class SinkRegistry:
    """Closed set of validated destination sinks."""

    def __init__(self, sinks: list[SinkDefinition] | tuple[SinkDefinition, ...] = ()) -> None:
        self._sinks: dict[str, SinkDefinition] = {}
        for sink in sinks:
            if not isinstance(sink, SinkDefinition):
                raise TypeError(f"Expected SinkDefinition, got {type(sink).__name__}")
            if sink.id in self._sinks:
                raise ValueError(f"Duplicate sink id: {sink.id!r}")
            self._sinks[sink.id] = sink

    def get(self, sink_id: str) -> SinkDefinition | None:
        return self._sinks.get(sink_id)

    def require(self, sink_id: str) -> SinkDefinition:
        _validate_sink_id(sink_id)
        sink = self._sinks.get(sink_id)
        if sink is None:
            raise ValueError(f"Unknown sink id: {sink_id!r}")
        return sink

    def all_sinks(self) -> dict[str, SinkDefinition]:
        return dict(self._sinks)


@dataclass(frozen=True)
class FlowDefinition:
    flow: str
    precedence: int
    out: dict[str, str] = field(default_factory=dict)
    archive_payload_mode: str = "redacted"
    trust_tier: str = "standard"
    human_approval_id: str | None = None
    redact: tuple[str, ...] | list[str] = ()
    sample_permille: int = 1000
    drop: bool = False
    shadow: bool = False
    actions: list[dict[str, Any]] | None = None


def _coerce_flow_def(flow_def: FlowDefinition | dict[str, Any]) -> FlowDefinition:
    if isinstance(flow_def, FlowDefinition):
        return flow_def
    if not isinstance(flow_def, dict):
        raise TypeError(f"Expected FlowDefinition or dict, got {type(flow_def).__name__}")
    for forbidden in _FORBIDDEN_FANOUT_OPS:
        if forbidden in flow_def:
            raise ValueError(
                f"Fan-out operator {forbidden!r} is forbidden by D-01 single-winner flow contract"
            )
    return FlowDefinition(
        flow=flow_def["flow"],
        precedence=flow_def["precedence"],
        out=dict(flow_def.get("out") or {}),
        archive_payload_mode=flow_def.get("archive_payload_mode", "redacted"),
        trust_tier=flow_def.get("trust_tier", "standard"),
        human_approval_id=flow_def.get("human_approval_id"),
        redact=list(flow_def.get("redact") or ()),
        sample_permille=flow_def.get("sample_permille", 1000),
        drop=bool(flow_def.get("drop", False)),
        shadow=bool(flow_def.get("shadow", False)),
        actions=flow_def.get("actions"),
    )


def compile_flow_row(
    flow_def: FlowDefinition | dict[str, Any], registry: SinkRegistry
) -> dict[str, Any]:
    """Validate a flow definition against <row_contract> and return its compiled decision row."""
    fd = _coerce_flow_def(flow_def)

    if not isinstance(fd.flow, str) or not fd.flow.strip():
        raise ValueError("Flow name must be a non-empty string")
    if fd.flow == "holding":
        raise ValueError("Flow name 'holding' is reserved")

    if type(fd.precedence) is not int:
        raise ValueError(f"Flow {fd.flow!r} precedence must be an int")

    if not isinstance(fd.drop, bool) or not isinstance(fd.shadow, bool):
        raise ValueError(f"Flow {fd.flow!r} drop and shadow must be booleans")

    if type(fd.sample_permille) is not int or not (0 <= fd.sample_permille <= 1000):
        raise ValueError(
            f"Flow {fd.flow!r} sample_permille must be an int in [0, 1000], got {fd.sample_permille!r}"
        )

    if fd.actions:
        for action in fd.actions:
            act_type = str((action or {}).get("type", "")).strip().lower()
            if act_type in _FORBIDDEN_FANOUT_OPS:
                raise ValueError(
                    f"Flow {fd.flow!r} uses forbidden fan-out action {act_type!r} (D-01)"
                )

    trust_tier = (fd.trust_tier or "").strip().lower()
    if trust_tier not in _ALLOWED_TRUST_TIERS:
        raise ValueError(f"Flow {fd.flow!r} has invalid trust_tier: {fd.trust_tier!r}")

    archive_mode = (fd.archive_payload_mode or "redacted").strip().lower()
    if archive_mode not in _ALLOWED_ARCHIVE_MODES:
        raise ValueError(
            f"Flow {fd.flow!r} has invalid archive_payload_mode: {fd.archive_payload_mode!r}"
        )

    if not isinstance(fd.out, dict):
        raise ValueError(f"Flow {fd.flow!r} out must be a dict")

    resolved_sinks: dict[str, SinkDefinition] = {}
    compiled_out: dict[str, str] = {}
    for sink_id, target in fd.out.items():
        sink_def = registry.require(sink_id)
        if not isinstance(target, str) or not target.strip():
            raise ValueError(
                f"Flow {fd.flow!r} sink {sink_id!r} target must be a non-empty string"
            )
        resolved_sinks[sink_id] = sink_def
        compiled_out[sink_id] = target

    # Rule 3: out must be non-empty unless drop is true; shadow still needs a destination even with drop=True
    if not compiled_out and (not fd.drop or fd.shadow):
        if fd.shadow:
            raise ValueError(
                f"Flow {fd.flow!r} is a shadow row and must name a non-vault destination sink"
            )
        raise ValueError(f"Flow {fd.flow!r} must define at least one sink in 'out' unless drop=True")

    vault_sinks = [sid for sid, sdef in resolved_sinks.items() if sdef.vault]
    non_vault_sinks = [sid for sid, sdef in resolved_sinks.items() if not sdef.vault]

    # Rule 6: shadow rows must name a non-vault sink and never write raw data to a vault
    if fd.shadow:
        if vault_sinks or archive_mode == "raw_vault":
            raise ValueError(
                f"Flow {fd.flow!r} is a shadow row and cannot use vault sinks or raw_vault mode"
            )
        if not non_vault_sinks:
            raise ValueError(
                f"Flow {fd.flow!r} is a shadow row and must name at least one non-vault sink"
            )

    # Rule 4: archive_payload_mode == "raw_vault" vs "redacted"
    if archive_mode == "raw_vault":
        if trust_tier != "high":
            raise ValueError(
                f"Flow {fd.flow!r} raw_vault archive requires trust_tier='high' (D-02)"
            )
        if not isinstance(fd.human_approval_id, str) or not fd.human_approval_id.strip():
            raise ValueError(
                f"Flow {fd.flow!r} raw_vault archive requires a non-empty human_approval_id (D-02)"
            )
        if len(vault_sinks) != 1:
            raise ValueError(
                f"Flow {fd.flow!r} raw_vault archive requires exactly one vault sink, got {len(vault_sinks)}"
            )
    else:
        if vault_sinks:
            raise ValueError(
                f"Flow {fd.flow!r} names vault sink(s) {vault_sinks!r} without archive_payload_mode='raw_vault'"
            )

    # Rule 5: drop=True (when not shadow) may name archive sinks only
    if fd.drop and not fd.shadow:
        non_archive = [sid for sid, sdef in resolved_sinks.items() if not sdef.is_archive]
        if non_archive:
            raise ValueError(
                f"Flow {fd.flow!r} has drop=True (non-shadow) and may name archive sinks only, got {non_archive!r}"
            )

    redact_list: list[str] = []
    for field_ref in fd.redact:
        if not isinstance(field_ref, str) or not field_ref.strip():
            raise ValueError(f"Flow {fd.flow!r} redact entries must be non-empty strings")
        if not (_REDACT_DOTTED_RE.fullmatch(field_ref) or _REDACT_BRACKET_RE.fullmatch(field_ref)):
            raise ValueError(
                f"Flow {fd.flow!r} redact entry {field_ref!r} must be a dotted path (a.b.c) "
                "or a field reference ([a][b])"
            )
        redact_list.append(field_ref)

    return {
        "flow": fd.flow,
        "out": compiled_out,
        "archive_payload_mode": archive_mode,
        "redact": redact_list,
        "sample_permille": fd.sample_permille,
        "drop": fd.drop,
        "shadow": fd.shadow,
    }


def validate_flows(
    flows: list[FlowDefinition | dict[str, Any]], registry: SinkRegistry
) -> list[dict[str, Any]]:
    """Validate a flow list, enforce unique names and precedences, and return rows sorted by precedence."""
    coerced = [_coerce_flow_def(f) for f in flows]
    seen_names: set[str] = set()
    seen_precedences: set[int] = set()
    compiled_pairs: list[tuple[int, dict[str, Any]]] = []

    for fd in coerced:
        if fd.flow in seen_names:
            raise ValueError(f"Duplicate flow name: {fd.flow!r}")
        seen_names.add(fd.flow)

        if type(fd.precedence) is not int:
            raise ValueError(f"Flow {fd.flow!r} precedence must be an int")
        if fd.precedence in seen_precedences:
            raise ValueError(
                f"Duplicate precedence {fd.precedence} on flow {fd.flow!r} (D-01 requires strict precedence ordering)"
            )
        seen_precedences.add(fd.precedence)

        row = compile_flow_row(fd, registry)
        compiled_pairs.append((fd.precedence, row))

    compiled_pairs.sort(key=lambda pair: pair[0])
    return [row for _, row in compiled_pairs]
