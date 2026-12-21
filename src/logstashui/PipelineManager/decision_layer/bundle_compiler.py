#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Deterministic release bundle compiler and pure-Python evaluator (D-01, D-04, D-05, D-13, D-14)."""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from PipelineManager.decision_layer.ast_eval import resolve_winning_flow, validate_ast
from PipelineManager.decision_layer.contracts import (
    DEFAULT_SCHEMA_PROFILES,
    FlowDefinition,
    SinkRegistry,
    validate_flows,
)
from PipelineManager.decision_layer.drain_engine import (
    DEFAULT_MASKING_RULES,
    WHITESPACE_CLASS,
    DrainMiner,
    TreeMatcher,
    compile_mask_rules,
)
from PipelineManager.decision_layer.fingerprint import (
    compute_fingerprint,
    format_fingerprint_key,
)
from PipelineManager.decision_layer.scrubber import scrub_bundle_templates
from PipelineManager.decision_layer.widening import WideningTracker

_STRUCTURAL_KEY_RE = re.compile(r"^s[0-9a-f]{16}$")

HOLDING_ROW: dict[str, Any] = {
    "flow": "holding",
    "out": {},
    "archive_payload_mode": "redacted",
    "redact": [],
    "sample_permille": 1000,
    "drop": False,
    "shadow": False,
}


@dataclass(frozen=True)
class BindingSpec:
    fingerprint_key: str
    flow: str
    when: dict[str, Any] | None = None


@dataclass(frozen=True)
class ReleaseInput:
    flows: Sequence[FlowDefinition | Mapping[str, Any]]
    bindings: Sequence[BindingSpec | Mapping[str, Any]]
    sink_registry: SinkRegistry
    drain_miner: DrainMiner | None = None
    templates: Sequence[Mapping[str, Any]] | None = None
    tree: Mapping[str, Mapping[str, Any]] | None = None
    masks: Mapping[str, Any] | None = None
    widening_tracker: WideningTracker | None = None
    pinned_keys: Sequence[str] = ()
    pinned_ids: Sequence[int] = ()
    min_support: int = 2
    template_rewrites: Mapping[str, str] | None = None
    rewrite_carried_versions: bool = True
    structural_keys: Sequence[str] | None = None
    schema_profiles: Mapping[str, Mapping[str, Any]] | None = None


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def _template_sort_key(entry: Mapping[str, Any]) -> tuple[int, int | str, int]:
    key = str(entry["key"])
    ver = int(entry.get("version", 1))
    if key.startswith("t") and key[1:].isdigit():
        return (0, int(key[1:]), ver)
    return (1, key, ver)


def _normalize_template_ref(ref: int | str) -> str:
    if isinstance(ref, int):
        return f"t{ref}"
    s = str(ref)
    if s.isdigit():
        return f"t{s}"
    return s


def _normalize_tree_refs(tree: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for length_key, node in tree.items():
        ids = [_normalize_template_ref(r) for r in node.get("ids", ())]
        children: dict[str, list[str]] = {}
        for tok, bucket in node.get("children", {}).items():
            children[str(tok)] = [_normalize_template_ref(r) for r in bucket]
        out[str(length_key)] = {"ids": ids, "children": children}
    return out


def _ensure_tree_position_for_pinned(
    tree: dict[str, dict[str, Any]],
    tkey: str,
    tokens: Sequence[str],
) -> None:
    """Ensure tkey is reachable in tree for its active pinned token length and token 0."""
    target_len = str(len(tokens))
    # Remove tkey from any existing bucket in case v2 had a different length or token 0
    for len_k, node in list(tree.items()):
        if tkey in node.get("ids", []):
            node["ids"] = [x for x in node["ids"] if x != tkey]
        children = node.get("children", {})
        for tok in list(children.keys()):
            if tkey in children[tok]:
                rem = [x for x in children[tok] if x != tkey]
                if rem:
                    children[tok] = rem
                else:
                    del children[tok]

    node = tree.setdefault(target_len, {"ids": [], "children": {}})
    if len(tokens) < 2:
        if tkey not in node["ids"]:
            node["ids"].append(tkey)
    else:
        bucket = node["children"].setdefault(tokens[0], [])
        if tkey not in bucket:
            bucket.append(tkey)


def _parse_fingerprint_key(fp_key: str) -> tuple[str, str, str, int]:
    parts = fp_key.rsplit("|", 2)
    if len(parts) != 3:
        raise ValueError(f"Invalid fingerprint_key {fp_key!r}: expected 3 '|'-separated parts")
    src_part, fhash, tpl_ref = parts
    if not src_part or not fhash or "@v" not in tpl_ref:
        raise ValueError(f"Invalid fingerprint_key {fp_key!r}: malformed template ref")
    tkey, ver_str = tpl_ref.rsplit("@v", 1)
    if not tkey or not ver_str.isdigit():
        raise ValueError(f"Invalid fingerprint_key {fp_key!r}: invalid '@v<n>' suffix")
    return src_part, fhash, tkey, int(ver_str)


def _extract_flow_precedences(
    flows: Sequence[FlowDefinition | Mapping[str, Any]],
) -> dict[str, int]:
    precedences: dict[str, int] = {}
    for item in flows:
        if isinstance(item, FlowDefinition):
            precedences[item.flow] = item.precedence
        else:
            precedences[str(item["flow"])] = int(item["precedence"])
    return precedences


def _normalize_binding(item: BindingSpec | Mapping[str, Any]) -> BindingSpec:
    if isinstance(item, BindingSpec):
        return item
    return BindingSpec(
        fingerprint_key=str(item["fingerprint_key"]),
        flow=str(item["flow"]),
        when=copy.deepcopy(item.get("when")),
    )


def compile_release(release_input: ReleaseInput) -> dict[str, bytes]:
    """Compile a deterministic release bundle (decisions, templates, tree, masks, schema_profiles)."""
    # 1. Validate every flow row against SinkRegistry (D-01, D-02, R-08)
    flow_rows = validate_flows(release_input.flows, release_input.sink_registry)
    flow_precedences = _extract_flow_precedences(release_input.flows)
    flows_map = {row["flow"]: row for row in sorted(flow_rows, key=lambda r: r["flow"])}

    # 2. Extract Drain state, masks, and schema_profiles
    if release_input.drain_miner is not None:
        raw_templates = (
            release_input.drain_miner.export_templates()
            if release_input.templates is None
            else copy.deepcopy(list(release_input.templates))
        )
        raw_tree = (
            release_input.drain_miner.export_tree()
            if release_input.tree is None
            else copy.deepcopy(dict(release_input.tree))
        )
        masks_obj = (
            {
                "whitespace": WHITESPACE_CLASS,
                "rules": [list(r) for r in release_input.drain_miner.mask_rules],
            }
            if release_input.masks is None
            else copy.deepcopy(dict(release_input.masks))
        )
    else:
        raw_templates = copy.deepcopy(list(release_input.templates or ()))
        raw_tree = copy.deepcopy(dict(release_input.tree or {}))
        masks_obj = (
            copy.deepcopy(dict(release_input.masks))
            if release_input.masks is not None
            else {
                "whitespace": WHITESPACE_CLASS,
                "rules": [list(r) for r in DEFAULT_MASKING_RULES],
            }
        )

    if not isinstance(masks_obj.get("whitespace"), str) or not isinstance(
        masks_obj.get("rules"), list
    ):
        raise ValueError("masks must contain 'whitespace' string and 'rules' list")
    # Validate regex compilation deterministically
    re.compile(masks_obj["whitespace"])
    compile_mask_rules([(str(r[0]), str(r[1])) for r in masks_obj["rules"]])

    schema_profiles = (
        copy.deepcopy(dict(release_input.schema_profiles))
        if release_input.schema_profiles is not None
        else copy.deepcopy(DEFAULT_SCHEMA_PROFILES)
    )
    for prof_name, prof_cfg in schema_profiles.items():
        if not isinstance(prof_cfg, dict) or "position_fields" not in prof_cfg:
            raise ValueError(
                f"schema_profile '{prof_name}' must be a dict containing 'position_fields'"
            )

    # 3. Normalize templates to {"key": "t<id>", "version": int, "tokens": [...]} & pin id@v1 (D-04)
    norm_templates: list[dict[str, Any]] = []
    norm_tree = _normalize_tree_refs(raw_tree)
    tracker = release_input.widening_tracker

    for tpl in raw_templates:
        if "key" in tpl:
            tkey = str(tpl["key"])
        elif "id" in tpl:
            tkey = f"t{int(tpl['id'])}"
        else:
            raise ValueError("Template entry must contain 'key' or 'id'")

        version = int(tpl.get("version", 1))
        tokens = list(tpl["tokens"])
        if tracker is not None:
            w_state = tracker.get_state(tkey)
            if w_state is not None:
                _, active_ver, active_toks = tracker.get_active_template(tkey)
                version = active_ver
                tokens = list(active_toks)
                _ensure_tree_position_for_pinned(norm_tree, tkey, tokens)

        entry: dict[str, Any] = {
            "key": tkey,
            "version": version,
            "tokens": tokens,
        }
        if "support_count" in tpl:
            entry["support_count"] = int(tpl["support_count"])
        elif "size" in tpl:
            entry["size"] = int(tpl["size"])
        if tpl.get("pinned"):
            entry["pinned"] = True
        norm_templates.append(entry)

    # 4. Run PRIV-01 scrubber (D-05): promote literals, re-bucket token 0, withhold low-support
    all_pinned_keys = {str(k) for k in release_input.pinned_keys} | {
        f"t{int(i)}" for i in release_input.pinned_ids
    }
    scrub_res = scrub_bundle_templates(
        norm_templates,
        norm_tree,
        min_support=release_input.min_support,
        pinned_keys=all_pinned_keys,
        run_conformance_check=True,
    )

    withheld_set = {str(k) for k in scrub_res.withheld_keys} | {
        _normalize_template_ref(i) for i in scrub_res.withheld_ids
    }
    active_templates: dict[str, dict[str, Any]] = {}
    serial_templates: list[dict[str, Any]] = []
    for tpl in scrub_res.templates:
        tkey = str(tpl["key"])
        ver = int(tpl.get("version", 1))
        clean_tpl = {"key": tkey, "version": ver, "tokens": list(tpl["tokens"])}
        active_templates[tkey] = clean_tpl
        serial_templates.append(clean_tpl)

    serial_templates.sort(key=_template_sort_key)

    # Deterministic tree ordering
    serial_tree: dict[str, dict[str, Any]] = {}
    for len_key in sorted(scrub_res.tree.keys(), key=lambda s: int(s) if s.isdigit() else 0):
        node = scrub_res.tree[len_key]
        serial_tree[len_key] = {
            "ids": list(node.get("ids", ())),
            "children": {tok: list(ids) for tok, ids in sorted(node.get("children", {}).items())},
        }

    # 5. Validate, rewrite (if applicable), and sort bindings by flow precedence
    rewrites = dict(release_input.template_rewrites or {})
    structural_allow = (
        set(str(k) for k in release_input.structural_keys)
        if release_input.structural_keys is not None
        else None
    )

    grouped: dict[str, list[tuple[int, int, dict[str, Any]]]] = {}
    for idx, raw_b in enumerate(release_input.bindings):
        binding = _normalize_binding(raw_b)
        src_part, fhash, tkey, ver = _parse_fingerprint_key(binding.fingerprint_key)

        # Explicit template key/ref rewrites
        ref_str = f"{tkey}@v{ver}"
        if ref_str in rewrites:
            target = rewrites[ref_str]
            if "@v" in target:
                tkey, v_s = target.rsplit("@v", 1)
                ver = int(v_s)
            else:
                tkey = target
        elif tkey in rewrites:
            target = rewrites[tkey]
            if "@v" in target:
                tkey, v_s = target.rsplit("@v", 1)
                ver = int(v_s)
            else:
                tkey = target

        if tkey in withheld_set:
            raise ValueError(
                f"Binding '{binding.fingerprint_key}' references withheld template '{tkey}'"
            )

        if tkey in active_templates:
            active_ver = int(active_templates[tkey]["version"])
            if ver != active_ver:
                w_state = tracker.get_state(tkey) if tracker is not None else None
                if (
                    w_state is not None
                    and release_input.rewrite_carried_versions
                    and not w_state.awaiting_approval
                    and ver < active_ver
                ):
                    ver = active_ver
                else:
                    raise ValueError(
                        f"Binding '{binding.fingerprint_key}' references template '{tkey}@v{ver}' "
                        f"(active version is '{tkey}@v{active_ver}')"
                    )
        else:
            if structural_allow is not None:
                if tkey not in structural_allow or ver != 1:
                    raise ValueError(
                        f"Binding '{binding.fingerprint_key}' references unknown template '{tkey}@v{ver}'"
                    )
            elif _STRUCTURAL_KEY_RE.match(tkey) and ver == 1:
                pass
            else:
                raise ValueError(
                    f"Binding '{binding.fingerprint_key}' references unknown template '{tkey}@v{ver}'"
                )

        if binding.flow not in flows_map:
            raise ValueError(
                f"Binding '{binding.fingerprint_key}' references unknown flow '{binding.flow}'"
            )

        validate_ast(binding.when)

        resolved_fp_key = f"{src_part}|{fhash}|{tkey}@v{ver}"
        grouped.setdefault(resolved_fp_key, []).append(
            (
                flow_precedences[binding.flow],
                idx,
                {"when": copy.deepcopy(binding.when), "flow": binding.flow},
            )
        )

    bindings_map: dict[str, list[dict[str, Any]]] = {}
    for fp_key in sorted(grouped.keys()):
        items = sorted(grouped[fp_key], key=lambda item: (item[0], item[1]))
        bindings_map[fp_key] = [entry for _, _, entry in items]

    decisions_obj = {
        "flows": flows_map,
        "bindings": bindings_map,
    }

    return {
        "decisions.json": _canonical_json_bytes(decisions_obj),
        "templates.json": _canonical_json_bytes(serial_templates),
        "tree.json": _canonical_json_bytes(serial_tree),
        "masks.json": _canonical_json_bytes(masks_obj),
        "schema_profiles.json": _canonical_json_bytes(schema_profiles),
    }


def _decode_json_member(raw: bytes | str) -> Any:
    if isinstance(raw, (bytes, bytearray)):
        return json.loads(raw.decode("utf-8"))
    return json.loads(raw)


def _apply_masks(
    text: str,
    ws_re: re.Pattern[str],
    compiled_rules: Sequence[tuple[re.Pattern[str], str]],
) -> str:
    collapsed = ws_re.sub(" ", text).strip(" ")
    if not collapsed:
        return ""
    masked = collapsed
    for rx, rep in compiled_rules:
        masked = rx.sub(rep, masked)
    return ws_re.sub(" ", masked).strip(" ")


class CompiledRelease:
    """Pre-parsed compiled release for fast pure-Python evaluation over large event streams."""

    def __init__(
        self,
        *,
        decisions: dict[str, Any],
        templates: list[dict[str, Any]],
        tree: dict[str, dict[str, Any]],
        masks: dict[str, Any],
        schema_profiles: dict[str, dict[str, Any]],
    ) -> None:
        self.decisions = decisions
        self.templates = templates
        self.tree = tree
        self.masks = masks
        self.schema_profiles = schema_profiles

        self._ws_re = re.compile(str(masks["whitespace"]))
        self._mask_rules = compile_mask_rules(
            [(str(r[0]), str(r[1])) for r in masks["rules"]]
        )
        self._matcher = TreeMatcher(templates, tree)
        self._template_versions: dict[str, int] = {
            str(t["key"]): int(t.get("version", 1)) for t in templates
        }

    @classmethod
    def from_files(cls, files: Mapping[str, bytes | str]) -> CompiledRelease:
        required = (
            "decisions.json",
            "templates.json",
            "tree.json",
            "masks.json",
            "schema_profiles.json",
        )
        for name in required:
            if name not in files:
                raise KeyError(f"Missing compiled release file: {name}")
        return cls(
            decisions=_decode_json_member(files["decisions.json"]),
            templates=_decode_json_member(files["templates.json"]),
            tree=_decode_json_member(files["tree.json"]),
            masks=_decode_json_member(files["masks.json"]),
            schema_profiles=_decode_json_member(files["schema_profiles.json"]),
        )

    def evaluate(self, event: dict[str, Any]) -> dict[str, Any]:
        """Evaluate a single event against the compiled release without mutating the event."""
        fp = compute_fingerprint(event, profiles=self.schema_profiles)
        if fp.body_kind == "text" and fp.body_text is not None:
            masked = _apply_masks(fp.body_text, self._ws_re, self._mask_rules)
            if not masked:
                return copy.deepcopy(HOLDING_ROW)
            matched_key = self._matcher.match(masked)
            if matched_key is None:
                return copy.deepcopy(HOLDING_ROW)
            tkey = str(matched_key)
            ver = self._template_versions[tkey]
            fp_key = format_fingerprint_key(
                fp.source_identity,
                fp.fieldset_hash,
                tkey,
                ver,
            )
        else:
            fp_key = fp.fingerprint_key

        binding_list = self.decisions.get("bindings", {}).get(fp_key)
        if not binding_list:
            return copy.deepcopy(HOLDING_ROW)

        winner = resolve_winning_flow(binding_list, self.decisions.get("flows", {}), event)
        if winner is None:
            return copy.deepcopy(HOLDING_ROW)
        return copy.deepcopy(winner)


_EVAL_CACHE: list[tuple[dict[str, bytes | str], CompiledRelease]] = []
_EVAL_CACHE_MAX = 4


def evaluate(files: Mapping[str, bytes | str] | CompiledRelease, event: dict[str, Any]) -> dict[str, Any]:
    """Evaluate an event reading only from the compiled release files (never mutating event)."""
    if isinstance(files, CompiledRelease):
        return files.evaluate(event)

    for cached_map, compiled in _EVAL_CACHE:
        if len(cached_map) == len(files) and all(
            k in cached_map and type(v) in (bytes, str) and cached_map[k] is v
            for k, v in files.items()
        ):
            return compiled.evaluate(event)

    compiled = CompiledRelease.from_files(files)
    if all(type(v) in (bytes, str) for v in files.values()):
        snapshot = dict(files)
        _EVAL_CACHE.insert(0, (snapshot, compiled))
        if len(_EVAL_CACHE) > _EVAL_CACHE_MAX:
            _EVAL_CACHE.pop()
    return compiled.evaluate(event)
