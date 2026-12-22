#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""PRIV-01 literal-template PII/PAN/secret <*> scrubber, token-0 re-bucketing, and singleton hold (D-05)."""

from __future__ import annotations

import copy
import ipaddress
import math
import re
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from PipelineManager.decision_layer.drain_engine import (
    TreeMatcher,
    validate_non_empty_tokens,
)

_PLACEHOLDER_TOKENS = frozenset(
    {"<*>", "<IP>", "<UUID>", "<HEX>", "<PID>", "[<PID>]", "<NUM>", "<PATH>"}
)

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
# Single-label hosts (user@localhost) and URL-encoded '@' (user%40example.com). The local
# part must be >=2 chars so decorator-like tokens ("@timestamp", "x@") stay unclassified.
# The host must start with a letter, so package specs like react@18.2.0 are not emails.
_EMAIL_LOCALHOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+\-]+@[A-Za-z][A-Za-z0-9\-]*(?:\.[A-Za-z0-9\-]+)*")
_EMAIL_PCT_RE = re.compile(r"[A-Za-z0-9._+\-]+%40[A-Za-z0-9][A-Za-z0-9.\-]*[A-Za-z0-9]", re.IGNORECASE)
_IPV4_PORT_RE = re.compile(r"^((?:[0-9]{1,3}\.){3}[0-9]{1,3})(?::[0-9]{1,5})?$")
_SECRET_PREFIX_RE = re.compile(
    r"^(?:"
    r"(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{8,}"
    r"|gh[pousr]_[A-Za-z0-9]{10,}"
    r"|github_pat_[A-Za-z0-9_]{12,}"
    r"|glpat-[A-Za-z0-9_\-]{10,}"
    r"|xox[baprs]-[A-Za-z0-9\-]{10,}"
    r"|A[KS]IA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_\-]{20,}"
    r"|eyJ[A-Za-z0-9_\-]{6,}\.eyJ[A-Za-z0-9_\-]{6,}(?:\.[A-Za-z0-9_\-]*)?"
    r"|bearer_[A-Za-z0-9._\-]{8,}"
    r")$",
    re.IGNORECASE,
)
# key=value / key:value where the KEY names a secret. Keys are matched whole (after
# lowercasing and '-' -> '_'), optionally with a snake/kebab prefix (db_password, x_api_key),
# so "bypass" / "tokenizer" / "sessions" do not match.
_SECRET_KEY_NAME_RE = re.compile(
    r"^(?:[a-z0-9]+_)*(?:password|passwd|pwd|pass|secret|token|api_?key|auth|authorization"
    r"|bearer|credentials?|private_?key|access_?key|session)$"
)
_KV_SPLIT_RE = re.compile(r"^([A-Za-z0-9_\-\"']{2,40})[=:](.+)$")
_HEX_DIGEST_RE = re.compile(r"^[0-9a-fA-F]{32,}$")
_ALNUM_RE = re.compile(r"^[A-Za-z0-9]+$")
_PAN_CANDIDATE_RE = re.compile(r"^[0-9][0-9\-]{11,22}[0-9]$")


@dataclass(frozen=True)
class ScrubPromotion:
    template_ref: int | str
    token_index: int
    reason: str


@dataclass(frozen=True)
class ScrubResult:
    templates: list[dict[str, Any]]
    tree: dict[str, dict[str, Any]]
    promotions: tuple[ScrubPromotion, ...]
    withheld_ids: tuple[int | str, ...]
    withheld_keys: tuple[str, ...]


def shannon_entropy(token: str) -> float:
    """Compute Shannon entropy in bits/character."""
    if not token:
        return 0.0
    counts: dict[str, int] = {}
    for ch in token:
        counts[ch] = counts.get(ch, 0) + 1
    length = len(token)
    ent = 0.0
    for c in counts.values():
        p = c / length
        ent -= p * math.log2(p)
    return ent


def is_luhn_pan(token: str) -> bool:
    """Return True if token is a 13-19 digit sequence passing Luhn checksum."""
    stripped = token.strip("[]()\"',;:")
    if not _PAN_CANDIDATE_RE.match(stripped):
        return False
    digits = [int(ch) for ch in stripped if ch.isdigit()]
    if not (13 <= len(digits) <= 19):
        return False
    total = 0
    parity = len(digits) % 2
    for idx, d in enumerate(digits):
        if idx % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


_IPV6_BRACKET_RE = re.compile(r"^\[([0-9A-Fa-f:.%a-zA-Z]+)\](?::[0-9]{1,5})?$")


def _is_ip_literal(token: str) -> bool:
    candidate = token.strip("\"',;")
    # key=value (host=10.0.0.5, src=10.0.0.5:443): inspect the value
    m_kv = _KV_SPLIT_RE.match(candidate)
    if m_kv and "=" in candidate:
        candidate = m_kv.group(2).strip("\"',;")
    # user@host where the host is an IP (root@10.0.0.5, admin@192.168.1.1:22) carries the IP.
    # A package spec such as react@18.2.0 has only three parts, so it is not an IP below.
    if "@" in candidate:
        candidate = candidate.rsplit("@", 1)[1]
    m6 = _IPV6_BRACKET_RE.match(candidate)
    if m6:
        candidate = m6.group(1)
    else:
        candidate = candidate.strip("[]:")
    m = _IPV4_PORT_RE.match(candidate)
    if m:
        candidate = m.group(1)
    if "/" in candidate and candidate.count("/") == 1:
        host, prefix = candidate.split("/", 1)
        if prefix.isdigit():
            candidate = host
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        return False


_LONG_ALNUM_MIN_LEN = 32
_LONG_ALNUM_ENTROPY = 4.4
_SECRET_ALPHABET_RE = re.compile(r"^[A-Za-z0-9_/+=-]+$")


def _is_high_entropy_secret(
    token: str, *, entropy_threshold: float = 3.7, min_entropy_len: int = 16
) -> bool:
    cleaned = token.strip("\"'`,;:()[]{}.")
    if len(cleaned) < min_entropy_len:
        return False
    # Ignore URLs/paths/dotted package names without mixed random digits
    if cleaned.startswith(("http://", "https://", "/")):
        return False
    # Inspect RHS on key=value literals (e.g. incarnation=<token>) without flagging config booleans
    if "=" in cleaned and not cleaned.endswith("="):
        _, rhs = cleaned.split("=", 1)
        cleaned = rhs.strip("\"'`,;:()[]{}.")
        if len(cleaned) < min_entropy_len:
            return False
    if _HEX_DIGEST_RE.match(cleaned):
        # MD5/SHA-1/SHA-256/session-id style hex blobs: classify regardless of entropy
        return True
    if (
        len(cleaned) >= _LONG_ALNUM_MIN_LEN
        and _ALNUM_RE.match(cleaned)
        and shannon_entropy(cleaned) >= _LONG_ALNUM_ENTROPY
    ):
        # Long digit-free random alnum string. Natural-language CamelCase identifiers sit
        # around 3.5-4.1 bits/char; random base62 of this length is >= 4.5.
        return True
    if not _SECRET_ALPHABET_RE.match(cleaned):
        return False
    # Base64 '=' padding may appear only at the tail
    if "=" in cleaned.rstrip("="):
        return False
    has_lower = any("a" <= c <= "z" for c in cleaned)
    has_upper = any("A" <= c <= "Z" for c in cleaned)
    has_digit = any("0" <= c <= "9" for c in cleaned)
    # Require digit mixing (or long 20+ char mixed-case base64 token with + or /) so normal identifiers
    # and hyphenated/snake_case component names do not false-positive.
    if not has_digit and not (
        len(cleaned) >= 20 and has_lower and has_upper and any(c in "+/" for c in cleaned)
    ):
        return False
    if not ((has_lower and has_digit) or (has_upper and has_digit) or (has_lower and has_upper)):
        return False
    return shannon_entropy(cleaned) >= entropy_threshold


def classify_literal_pii(
    token: str,
    *,
    entropy_threshold: float = 3.7,
    min_entropy_len: int = 16,
) -> str | None:
    """Return PII/secret classification reason if token must promote to <*>, else None."""
    if not token or token in _PLACEHOLDER_TOKENS:
        return None
    # Strip wrapping punctuation for literal checks, but never mutate original if clean
    core = token.strip("\"'`,;()<>")
    if not core or core in _PLACEHOLDER_TOKENS:
        return None

    if _EMAIL_RE.search(core) or _EMAIL_LOCALHOST_RE.fullmatch(core) or _EMAIL_PCT_RE.fullmatch(core):
        return "email"
    if _is_ip_literal(token):
        return "ip_literal"
    if is_luhn_pan(token):
        return "luhn_pan"
    if _SECRET_PREFIX_RE.match(core):
        return "secret_prefix"
    # Use the unmodified token for key/value so "password=<*>" keeps its placeholder intact
    # (core strips the trailing '>' which would turn "<*>" into "<*").
    kv_m = _KV_SPLIT_RE.match(token.strip("\"'`,;()"))
    if kv_m:
        key = kv_m.group(1).strip("\"'").lower().replace("-", "_")
        rhs = kv_m.group(2).strip("\"'`,;()")
        if _SECRET_KEY_NAME_RE.match(key) and rhs and rhs not in _PLACEHOLDER_TOKENS:
            return "secret_kv"
    if _is_high_entropy_secret(
        core, entropy_threshold=entropy_threshold, min_entropy_len=min_entropy_len
    ):
        return "high_entropy"
    return None


def _template_ref_for_tree(tpl: dict[str, Any]) -> int | str:
    if "id" in tpl:
        return int(tpl["id"])
    return str(tpl["key"])


def _remove_ref_from_tree(tree: dict[str, dict[str, Any]], length_key: str, ref: int | str) -> None:
    node = tree.get(length_key)
    if node is None:
        return
    if ref in node.get("ids", []):
        node["ids"] = [x for x in node["ids"] if x != ref]
    children = node.get("children", {})
    empty_buckets: list[str] = []
    for tok, ids in children.items():
        if ref in ids:
            filtered = [x for x in ids if x != ref]
            if filtered:
                children[tok] = filtered
            else:
                empty_buckets.append(tok)
    for tok in empty_buckets:
        del children[tok]


def _rebucket_token0_in_tree(
    tree: dict[str, dict[str, Any]],
    length_key: str,
    ref: int | str,
    old_tok0: str,
    param_str: str,
) -> None:
    node = tree.get(length_key)
    if node is None:
        return
    children = node.setdefault("children", {})
    old_bucket = children.get(old_tok0)
    if old_bucket is not None and ref in old_bucket:
        remaining = [x for x in old_bucket if x != ref]
        if remaining:
            children[old_tok0] = remaining
        else:
            del children[old_tok0]
    wildcard_bucket = children.setdefault(param_str, [])
    if ref not in wildcard_bucket:
        wildcard_bucket.append(ref)


def _synthetic_sample_for_tokens(tokens: Sequence[str], param_str: str) -> str:
    """Build a non-empty masked sample line matching a scrubbed template for conformance check."""
    out: list[str] = []
    for tok in tokens:
        if tok == param_str:
            out.append("SAMPLEVAL")
        else:
            out.append(tok)
    return " ".join(out)


def verify_scrubbed_tree_conformance(
    templates: Sequence[dict[str, Any]],
    tree: dict[str, dict[str, Any]],
    *,
    param_str: str = "<*>",
) -> None:
    """Assert zero empty tokens and verify every scrubbed template resolves via TreeMatcher."""
    matcher = TreeMatcher(templates, tree, param_str=param_str)
    for tpl in templates:
        tokens = validate_non_empty_tokens(tpl["tokens"], context="scrubbed_template")
        sample_line = _synthetic_sample_for_tokens(tokens, param_str)
        matched = matcher.match(sample_line)
        if matched is None:
            ref = _template_ref_for_tree(tpl)
            raise ValueError(
                f"Post-scrub conformance check failed for template {ref!r}: tree.json did not match synthetic sample"
            )


def scrub_bundle_templates(
    templates: Sequence[dict[str, Any]],
    tree: dict[str, dict[str, Any]],
    *,
    min_support: int = 2,
    pinned_ids: Iterable[int] = (),
    pinned_keys: Iterable[str] = (),
    entropy_threshold: float = 3.7,
    min_entropy_len: int = 16,
    param_str: str = "<*>",
    run_conformance_check: bool = True,
) -> ScrubResult:
    """Promote literal PII/PAN/secret tokens to <*>, re-bucket token 0, and withhold unpinned singletons (D-05, PRIV-01)."""
    if min_support < 1:
        raise ValueError("min_support must be >= 1")
    pinned_id_set = {int(i) for i in pinned_ids}
    pinned_key_set = {str(k) for k in pinned_keys}

    new_tree: dict[str, dict[str, Any]] = copy.deepcopy(tree)
    kept_templates: list[dict[str, Any]] = []
    promotions: list[ScrubPromotion] = []
    withheld_ids: list[int | str] = []
    withheld_keys: list[str] = []

    for tpl in templates:
        tpl_copy = copy.deepcopy(tpl)
        tokens = list(validate_non_empty_tokens(tpl_copy["tokens"], context="template"))
        ref = _template_ref_for_tree(tpl_copy)
        tkey = str(tpl_copy.get("key") or f"t{ref}")

        support_raw = tpl_copy.get("support_count", tpl_copy.get("size"))
        is_pinned = bool(
            tpl_copy.get("pinned", False)
            or (isinstance(ref, int) and ref in pinned_id_set)
            or tkey in pinned_key_set
        )
        if support_raw is not None and int(support_raw) < min_support and not is_pinned:
            withheld_ids.append(ref)
            withheld_keys.append(tkey)
            _remove_ref_from_tree(new_tree, str(len(tokens)), ref)
            continue

        orig_tok0 = tokens[0] if tokens else None
        for idx, tok in enumerate(tokens):
            reason = classify_literal_pii(
                tok,
                entropy_threshold=entropy_threshold,
                min_entropy_len=min_entropy_len,
            )
            if reason is not None:
                tokens[idx] = param_str
                promotions.append(ScrubPromotion(template_ref=ref, token_index=idx, reason=reason))

        validate_non_empty_tokens(tokens, context="scrubbed_template")
        tpl_copy["tokens"] = tokens

        if len(tokens) >= 2 and orig_tok0 is not None and orig_tok0 != param_str and tokens[0] == param_str:
            _rebucket_token0_in_tree(new_tree, str(len(tokens)), ref, orig_tok0, param_str)

        kept_templates.append(tpl_copy)

    if run_conformance_check:
        verify_scrubbed_tree_conformance(kept_templates, new_tree, param_str=param_str)

    return ScrubResult(
        templates=kept_templates,
        tree=new_tree,
        promotions=tuple(promotions),
        withheld_ids=tuple(withheld_ids),
        withheld_keys=tuple(withheld_keys),
    )
