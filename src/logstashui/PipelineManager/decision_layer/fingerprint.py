#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Read-only schema_profiles extractor, instance-free source_identity, and universal fingerprinter (D-03, D-09, D-10)."""

from __future__ import annotations

import functools
import hashlib
import ipaddress
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from PipelineManager.decision_layer.contracts import DEFAULT_SCHEMA_PROFILES

_WS_RE = re.compile(r"\s+")
_FIELDSET_HASH_LEN = 16
MISSING = object()
_MISSING = MISSING


@dataclass(frozen=True)
class FingerprintResult:
    source_identity: str
    fieldset_hash: str
    template_key: str
    template_version: int
    fingerprint_key: str
    body_kind: str
    body_text: str | None
    structural_tokens: tuple[str, ...]


def normalize_text(text: str) -> str:
    """Apply UTF-8 NFC normalization and Python whitespace folding (D-03)."""
    return _WS_RE.sub(" ", unicodedata.normalize("NFC", text)).strip()


def escape_source_identity(source_identity: str) -> str:
    """Percent-escape '%' and '|' inside source_identity for fingerprint key framing."""
    return source_identity.replace("%", "%25").replace("|", "%7C")


def format_fingerprint_key(
    source_identity: str,
    fieldset_hash: str,
    template_key: str,
    template_version: int = 1,
) -> str:
    """Format `<source_identity>|<fieldset_hash>|<template_key>@v<n>`."""
    escaped = escape_source_identity(source_identity)
    return f"{escaped}|{fieldset_hash}|{template_key}@v{template_version}"


def get_nested_value(event: Any, dotted_path: str) -> Any:
    """Read-only lookup supporting nested dicts, literal dotted keys, and integer list indices."""
    if not isinstance(event, dict) or not dotted_path:
        return _MISSING
    if dotted_path in event:
        return event[dotted_path]

    parts = dotted_path.split(".")
    cur: Any = event
    i = 0
    while i < len(parts):
        if isinstance(cur, dict):
            matched = False
            # Prefer longest literal dotted key match at current level (e.g., "service.name" inside attributes)
            for end in range(len(parts), i, -1):
                candidate = ".".join(parts[i:end])
                if candidate in cur:
                    cur = cur[candidate]
                    i = end
                    matched = True
                    break
            if not matched:
                return _MISSING
        elif isinstance(cur, list):
            idx_str = parts[i]
            if not idx_str.isdigit():
                return _MISSING
            idx = int(idx_str)
            if idx < 0 or idx >= len(cur):
                return _MISSING
            cur = cur[idx]
            i += 1
        else:
            return _MISSING
    return cur


def detect_profile_name(
    event: dict[str, Any], profiles: dict[str, dict[str, Any]] | None = None
) -> str:
    """Deterministically detect schema profile without mutating the event."""
    prof_map = profiles or DEFAULT_SCHEMA_PROFILES
    if not isinstance(event, dict):
        return "otel_native"
    # Check syslog / ecs_beats explicit markers first, then otel_native default
    for candidate in ("syslog", "ecs_beats", "otel_native"):
        if candidate not in prof_map:
            continue
        for marker in prof_map[candidate].get("detect_paths", ()):
            if get_nested_value(event, marker) is not _MISSING:
                return candidate
    return "otel_native" if "otel_native" in prof_map else next(iter(prof_map))


def _resolve_profile(
    event: dict[str, Any],
    profile_name: str | None,
    profiles: dict[str, dict[str, Any]] | None,
) -> tuple[str, dict[str, Any]]:
    prof_map = profiles or DEFAULT_SCHEMA_PROFILES
    name = profile_name or detect_profile_name(event, prof_map)
    if name not in prof_map:
        raise ValueError(f"Unknown schema profile: {name!r}")
    return name, prof_map[name]


def _is_ip_literal(value: str) -> bool:
    candidate = value.strip()
    if "%" in candidate:
        candidate = candidate.split("%", 1)[0]
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        return False


def _is_valid_source_candidate(value: Any, *, allow_unknown_service: bool = False) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = normalize_text(value)
    if not cleaned:
        return None
    if not allow_unknown_service:
        lower = cleaned.lower()
        if lower == "unknown_service" or lower.startswith("unknown_service:"):
            return None
    if _is_ip_literal(cleaned):
        return None
    return cleaned


def resolve_source_identity(
    event: dict[str, Any],
    profile_name: str | None = None,
    profiles: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Resolve instance-free source_identity following D-10 fallback chain."""
    _, profile = _resolve_profile(event, profile_name, profiles)

    # 1. service.name (skipping unknown_service*)
    for path in profile.get("service_name_paths", ()):
        val = get_nested_value(event, path)
        if val is not _MISSING:
            cand = _is_valid_source_candidate(val, allow_unknown_service=False)
            if cand is not None:
                return cand

    # 2. otel.scope.name / event.dataset
    for path in profile.get("scope_name_paths", ()):
        val = get_nested_value(event, path)
        if val is not _MISSING:
            cand = _is_valid_source_candidate(val, allow_unknown_service=True)
            if cand is not None:
                return cand

    # 3. K8s workload controller (deployment / daemonset / statefulset — never pod)
    for path in profile.get("k8s_workload_paths", ()):
        val = get_nested_value(event, path)
        if val is not _MISSING:
            cand = _is_valid_source_candidate(val, allow_unknown_service=True)
            if cand is not None:
                return cand

    # 4. process.executable.name / syslog.appname
    for path in profile.get("executable_paths", ()):
        val = get_nested_value(event, path)
        if val is not _MISSING:
            cand = _is_valid_source_candidate(val, allow_unknown_service=True)
            if cand is not None:
                return cand

    # 5. input_tag
    for path in profile.get("input_tag_paths", ()):
        val = get_nested_value(event, path)
        if val is not _MISSING:
            cand = _is_valid_source_candidate(val, allow_unknown_service=True)
            if cand is not None:
                return cand

    return "unknown"


@functools.lru_cache(maxsize=16384)
def _matches_ignored_prefix(path: str, ignored_prefixes: tuple[str, ...]) -> bool:
    for prefix in ignored_prefixes:
        if path == prefix or path.startswith(prefix + "."):
            return True
    # Also check subpaths under common attribute containers (e.g. resource.attributes.k8s.pod.name)
    for container in ("resource.attributes.", "attributes.", "labels.", "fields."):
        if path.startswith(container):
            sub = path[len(container):]
            for prefix in ignored_prefixes:
                if sub == prefix or sub.startswith(prefix + "."):
                    return True
    return False


def _collect_field_paths(
    obj: Any,
    prefix: str,
    ignored_prefixes: tuple[str, ...],
    out_paths: set[str],
) -> None:
    if isinstance(obj, dict):
        if not obj and prefix and not _matches_ignored_prefix(prefix, ignored_prefixes):
            out_paths.add(prefix)
            return
        for key, val in obj.items():
            key_str = str(key)
            full_path = f"{prefix}.{key_str}" if prefix else key_str
            if _matches_ignored_prefix(full_path, ignored_prefixes):
                continue
            _collect_field_paths(val, full_path, ignored_prefixes, out_paths)
    elif isinstance(obj, list):
        if prefix and not _matches_ignored_prefix(prefix, ignored_prefixes):
            out_paths.add(prefix)
    else:
        if prefix and not _matches_ignored_prefix(prefix, ignored_prefixes):
            out_paths.add(prefix)


def compute_fieldset_hash(
    event: dict[str, Any],
    profile_name: str | None = None,
    profiles: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Compute sorted canonical payload keyset SHA-256 prefix stripping volatile envelope keys."""
    _, profile = _resolve_profile(event, profile_name, profiles)
    ignored = tuple(profile.get("ignored_prefixes", ()))
    paths: set[str] = set()
    if isinstance(event, dict):
        _collect_field_paths(event, "", ignored, paths)
    canonical = "\n".join(sorted(paths))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:_FIELDSET_HASH_LEN]


def _extract_body_value(event: dict[str, Any], profile: dict[str, Any]) -> Any:
    for path in profile.get("body_paths", ()):
        val = get_nested_value(event, path)
        if val is not _MISSING:
            return val
    return None


def _synthesize_structural_template(
    event: dict[str, Any],
    profile: dict[str, Any],
    body_val: Any,
    body_kind: str,
) -> tuple[str, tuple[str, ...]]:
    tokens: list[str] = ["<EMPTY>" if body_kind == "empty" else "<STRUCT>"]

    for field_path in profile.get("structural_fields", ()):
        val = get_nested_value(event, field_path)
        if val is not _MISSING and val is not None:
            norm_val = normalize_text(str(val))
            if norm_val:
                tokens.append(f"{field_path}={norm_val}")

    if isinstance(body_val, dict):
        body_paths: set[str] = set()
        _collect_field_paths(body_val, "body", (), body_paths)
        for p in sorted(body_paths):
            tokens.append(f"key:{p}")

    # Guarantee non-empty tokens invariant
    non_empty = tuple(tok for tok in tokens if tok)
    canonical = "\x1f".join(non_empty)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:_FIELDSET_HASH_LEN]
    return f"s{digest}", non_empty


def compute_fingerprint(
    event: dict[str, Any],
    profile_name: str | None = None,
    profiles: dict[str, dict[str, Any]] | None = None,
    template_key: str | None = None,
    template_version: int = 1,
) -> FingerprintResult:
    """Compute universal fingerprint tuple without mutating the input event (D-03, D-09, D-10)."""
    _, profile = _resolve_profile(event, profile_name, profiles)
    source_identity = resolve_source_identity(event, profile_name, profiles)
    fieldset_hash = compute_fieldset_hash(event, profile_name, profiles)
    body_val = _extract_body_value(event, profile)

    if isinstance(body_val, dict):
        body_kind = "structured"
        body_text = None
        synth_key, structural_tokens = _synthesize_structural_template(
            event, profile, body_val, body_kind
        )
        resolved_tkey = template_key or synth_key
    elif body_val is None:
        body_kind = "empty"
        body_text = None
        synth_key, structural_tokens = _synthesize_structural_template(
            event, profile, None, body_kind
        )
        resolved_tkey = template_key or synth_key
    else:
        norm = normalize_text(str(body_val))
        if not norm:
            body_kind = "empty"
            body_text = None
            synth_key, structural_tokens = _synthesize_structural_template(
                event, profile, None, body_kind
            )
            resolved_tkey = template_key or synth_key
        else:
            body_kind = "text"
            body_text = norm
            structural_tokens = ()
            resolved_tkey = template_key or "t_pending"

    fp_key = format_fingerprint_key(
        source_identity, fieldset_hash, resolved_tkey, template_version
    )
    return FingerprintResult(
        source_identity=source_identity,
        fieldset_hash=fieldset_hash,
        template_key=resolved_tkey,
        template_version=template_version,
        fingerprint_key=fp_key,
        body_kind=body_kind,
        body_text=body_text,
        structural_tokens=structural_tokens,
    )
