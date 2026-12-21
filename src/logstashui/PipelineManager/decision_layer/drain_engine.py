#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Pure-Python stdlib-JSON Drain miner, routing tree builder, and matcher (D-11, D-15)."""

from __future__ import annotations

import json
import re
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

WHITESPACE_CLASS = (
    r"[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680"
    r"\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+"
)
_WS_RE = re.compile(WHITESPACE_CLASS)

_B = r"(?<![A-Za-z0-9_])"
_E = r"(?![A-Za-z0-9_])"

DEFAULT_MASKING_RULES: tuple[tuple[str, str], ...] = (
    (_B + r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}" + _E, "<IP>"),
    (
        _B
        + r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
        + _E,
        "<UUID>",
    ),
    (_B + r"0x[0-9a-fA-F]+" + _E + r"|" + _B + r"[0-9a-fA-F]{8,64}" + _E, "<HEX>"),
    (r"\[[0-9]+\]", "[<PID>]"),
    (_B + r"[0-9]+" + _E, "<NUM>"),
    (r"/(?:[a-zA-Z0-9_\-\.]+/)+[a-zA-Z0-9_\-\.]+", "<PATH>"),
)

_COMPILED_DEFAULT_MASKING: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pat), rep) for pat, rep in DEFAULT_MASKING_RULES
)

KNOWN_MASK_NAMES: tuple[str, ...] = ("*", "IP", "UUID", "HEX", "PID", "NUM", "PATH")
_KNOWN_MASK_RE = re.compile(r"<\*>|<(?:" + "|".join(KNOWN_MASK_NAMES[1:]) + r")>")


def validate_non_empty_tokens(tokens: Sequence[str], *, context: str = "template") -> tuple[str, ...]:
    """Assert that every token is a non-empty string with no embedded whitespace (D-15)."""
    validated: list[str] = []
    for idx, tok in enumerate(tokens):
        if not isinstance(tok, str) or tok == "":
            raise ValueError(f"{context} contains empty token at index {idx}")
        if _WS_RE.search(tok):
            raise ValueError(f"{context} token at index {idx} contains whitespace: {tok!r}")
        validated.append(tok)
    return tuple(validated)


def compile_mask_rules(
    rules: Sequence[tuple[str, str]] | None = None,
) -> tuple[tuple[re.Pattern[str], str], ...]:
    """Compile and validate masking rules so replacements never emit empty or multi-token text."""
    if rules is None:
        return _COMPILED_DEFAULT_MASKING
    compiled: list[tuple[re.Pattern[str], str]] = []
    for pat, rep in rules:
        if not isinstance(rep, str) or rep == "":
            raise ValueError("Mask replacement must be a non-empty token string")
        if _WS_RE.search(rep):
            raise ValueError(f"Mask replacement {rep!r} must not contain whitespace")
        compiled.append((re.compile(pat), rep))
    return tuple(compiled)


def mask_message(
    msg: str,
    *,
    enabled: bool = True,
    rules: Sequence[tuple[str, str]] | None = None,
    compiled_rules: tuple[tuple[re.Pattern[str], str], ...] | None = None,
) -> str:
    """Fold whitespace and transiently mask variables without mutating caller objects (D-11)."""
    if not isinstance(msg, str):
        msg = str(msg)
    folded = _WS_RE.sub(" ", msg).strip(" ")
    if not enabled or folded == "":
        return folded
    active_rules = compiled_rules if compiled_rules is not None else compile_mask_rules(rules)
    out = folded
    for rx, rep in active_rules:
        out = rx.sub(rep, out)
    # Re-fold in case a regex matched boundary spaces or left redundant spaces
    out = _WS_RE.sub(" ", out).strip(" ")
    return out


def tokenize_masked(masked: str, extra_delimiters: Sequence[str] = ()) -> list[str]:
    """Split a masked line into non-empty tokens identically to Drain3's get_content_as_tokens."""
    content = masked.strip()
    for delimiter in extra_delimiters:
        content = content.replace(delimiter, " ")
    tokens = content.split()
    validate_non_empty_tokens(tokens, context="masked_message")
    return tokens


def compile_template_regex(template: str | Sequence[str]) -> re.Pattern[str]:
    """Build a Spike-003-safe template regex that never matches empty tokens or swallows spaces (D-15)."""
    if isinstance(template, str):
        tokens = template.split()
    else:
        tokens = list(template)
    validate_non_empty_tokens(tokens, context="template")
    if not tokens:
        return re.compile(r"^$")
    parts: list[str] = []
    for tok in tokens:
        segments = _KNOWN_MASK_RE.split(tok)
        if len(segments) == 1:
            parts.append(re.escape(tok))
        elif all(seg == "" for seg in segments):
            # Pure mask token (e.g. "<*>"): must match at least one non-whitespace char.
            parts.append(r"\S+?")
        else:
            parts.append(r"\S+?".join(re.escape(seg) for seg in segments))
    return re.compile(r"^" + r"\s+".join(parts) + r"$")


@dataclass
class LogCluster:
    log_template_tokens: tuple[str, ...]
    cluster_id: int
    size: int = 1

    def __init__(self, log_template_tokens: Sequence[str], cluster_id: int, size: int = 1) -> None:
        self.log_template_tokens = validate_non_empty_tokens(
            list(log_template_tokens), context="cluster"
        )
        self.cluster_id = int(cluster_id)
        self.size = int(size)

    def get_template(self) -> str:
        return " ".join(self.log_template_tokens)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.cluster_id,
            "tokens": list(self.log_template_tokens),
            "size": self.size,
        }


class DrainNode:
    __slots__ = ("key_to_child_node", "cluster_ids")

    def __init__(self) -> None:
        self.key_to_child_node: dict[str, DrainNode] = {}
        self.cluster_ids: list[int] = []

    def to_dict(self) -> dict[str, Any]:
        return {
            "ids": list(self.cluster_ids),
            "children": {k: v.to_dict() for k, v in self.key_to_child_node.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DrainNode:
        node = cls()
        node.cluster_ids = [int(cid) for cid in data.get("ids", ())]
        for k, child_data in data.get("children", {}).items():
            if not isinstance(k, str) or k == "":
                raise ValueError("DrainNode child routing key must be non-empty")
            node.key_to_child_node[k] = cls.from_dict(child_data)
        return node


class _ClusterStore:
    """Dict or OrderedDict-backed LRU cluster map matching drain3's non-touching get()."""

    def __init__(self, max_clusters: int | None = None) -> None:
        self.max_clusters = max_clusters
        self._data: dict[int, LogCluster] | OrderedDict[int, LogCluster] = (
            OrderedDict() if max_clusters is not None else {}
        )

    def get(self, cluster_id: int) -> LogCluster | None:
        return self._data.get(cluster_id)

    def touch(self, cluster_id: int) -> None:
        if isinstance(self._data, OrderedDict) and cluster_id in self._data:
            self._data.move_to_end(cluster_id)

    def set(self, cluster_id: int, cluster: LogCluster) -> None:
        if isinstance(self._data, OrderedDict):
            if cluster_id in self._data:
                self._data.move_to_end(cluster_id)
            elif self.max_clusters is not None and len(self._data) >= self.max_clusters:
                self._data.popitem(last=False)
        self._data[cluster_id] = cluster

    def __contains__(self, cluster_id: int) -> bool:
        return cluster_id in self._data

    def __len__(self) -> int:
        return len(self._data)

    def values(self) -> Iterable[LogCluster]:
        return self._data.values()

    def items(self) -> Iterable[tuple[int, LogCluster]]:
        return self._data.items()


class DrainMiner:
    """Pure-Python Drain miner and matcher with stdlib JSON persistence."""

    def __init__(
        self,
        *,
        sim_th: float = 0.5,
        depth: int = 4,
        max_children: int = 100,
        max_clusters: int | None = None,
        extra_delimiters: Sequence[str] = (),
        param_str: str = "<*>",
        parametrize_numeric_tokens: bool = True,
        masking_enabled: bool = False,
        mask_rules: Sequence[tuple[str, str]] | None = None,
        reverse_tie_break: bool = False,
    ) -> None:
        if depth < 3:
            raise ValueError("depth argument must be at least 3")
        if not param_str or _WS_RE.search(param_str):
            raise ValueError("param_str must be a non-empty token without whitespace")
        self.depth = depth
        self.max_node_depth = depth - 2
        self.sim_th = sim_th
        self.max_children = max_children
        self.max_clusters = max_clusters
        self.extra_delimiters = tuple(extra_delimiters)
        self.param_str = param_str
        self.parametrize_numeric_tokens = parametrize_numeric_tokens
        self.masking_enabled = masking_enabled
        self.mask_rules = tuple(mask_rules) if mask_rules is not None else DEFAULT_MASKING_RULES
        self._compiled_masks = compile_mask_rules(self.mask_rules)
        self.reverse_tie_break = reverse_tie_break

        self.root_node = DrainNode()
        self.id_to_cluster = _ClusterStore(max_clusters=max_clusters)
        self.clusters_counter = 0

    @property
    def clusters(self) -> list[LogCluster]:
        return list(self.id_to_cluster.values())

    @staticmethod
    def has_numbers(s: str) -> bool:
        return any(char.isdigit() for char in s)

    def _prepare_tokens(self, content: str) -> list[str]:
        if self.masking_enabled:
            content = mask_message(content, enabled=True, compiled_rules=self._compiled_masks)
        return tokenize_masked(content, self.extra_delimiters)

    def get_seq_distance(
        self, seq1: Sequence[str], seq2: Sequence[str], include_params: bool
    ) -> tuple[float, int]:
        if len(seq1) == 0:
            return 1.0, 0
        sim_tokens = 0
        param_count = 0
        for token1, token2 in zip(seq1, seq2):
            if token1 == self.param_str:
                param_count += 1
                continue
            if token1 == token2:
                sim_tokens += 1
        if include_params:
            sim_tokens += param_count
        return float(sim_tokens) / len(seq1), param_count

    def fast_match(
        self,
        cluster_ids: Sequence[int],
        tokens: Sequence[str],
        sim_th: float,
        include_params: bool,
    ) -> LogCluster | None:
        max_sim = -1.0
        max_param_count = -1
        best_cluster: LogCluster | None = None
        for cluster_id in cluster_ids:
            cluster = self.id_to_cluster.get(cluster_id)
            if cluster is None:
                continue
            cur_sim, param_count = self.get_seq_distance(
                cluster.log_template_tokens, tokens, include_params
            )
            if self.reverse_tie_break:
                better = cur_sim > max_sim or (
                    cur_sim == max_sim and (best_cluster is None or param_count < max_param_count)
                )
            else:
                better = cur_sim > max_sim or (
                    cur_sim == max_sim and param_count > max_param_count
                )
            if better:
                max_sim = cur_sim
                max_param_count = param_count
                best_cluster = cluster
        if max_sim >= sim_th:
            return best_cluster
        return None

    def tree_search(
        self,
        root_node: DrainNode,
        tokens: Sequence[str],
        sim_th: float,
        include_params: bool,
    ) -> LogCluster | None:
        token_count = len(tokens)
        cur_node = root_node.key_to_child_node.get(str(token_count))
        if cur_node is None:
            return None
        if token_count == 0:
            if not cur_node.cluster_ids:
                return None
            return self.id_to_cluster.get(cur_node.cluster_ids[0])

        cur_node_depth = 1
        for token in tokens:
            if cur_node_depth >= self.max_node_depth:
                break
            if cur_node_depth == token_count:
                break
            key_to_child = cur_node.key_to_child_node
            next_node = key_to_child.get(token)
            if next_node is None:
                next_node = key_to_child.get(self.param_str)
            if next_node is None:
                return None
            cur_node = next_node
            cur_node_depth += 1

        return self.fast_match(cur_node.cluster_ids, tokens, sim_th, include_params)

    def _add_seq_to_prefix_tree(self, root_node: DrainNode, cluster: LogCluster) -> None:
        token_count = len(cluster.log_template_tokens)
        token_count_str = str(token_count)
        if token_count_str not in root_node.key_to_child_node:
            first_layer_node = DrainNode()
            root_node.key_to_child_node[token_count_str] = first_layer_node
        else:
            first_layer_node = root_node.key_to_child_node[token_count_str]

        cur_node = first_layer_node
        if token_count == 0:
            cur_node.cluster_ids = [cluster.cluster_id]
            return

        current_depth = 1
        for token in cluster.log_template_tokens:
            if token == "":
                raise ValueError("Cannot index empty token into prefix tree")
            if current_depth >= self.max_node_depth or current_depth >= token_count:
                new_cluster_ids = [
                    cid for cid in cur_node.cluster_ids if cid in self.id_to_cluster
                ]
                new_cluster_ids.append(cluster.cluster_id)
                cur_node.cluster_ids = new_cluster_ids
                break

            if token not in cur_node.key_to_child_node:
                if self.parametrize_numeric_tokens and self.has_numbers(token):
                    if self.param_str not in cur_node.key_to_child_node:
                        new_node = DrainNode()
                        cur_node.key_to_child_node[self.param_str] = new_node
                        cur_node = new_node
                    else:
                        cur_node = cur_node.key_to_child_node[self.param_str]
                else:
                    if self.param_str in cur_node.key_to_child_node:
                        if len(cur_node.key_to_child_node) < self.max_children:
                            new_node = DrainNode()
                            cur_node.key_to_child_node[token] = new_node
                            cur_node = new_node
                        else:
                            cur_node = cur_node.key_to_child_node[self.param_str]
                    else:
                        if len(cur_node.key_to_child_node) + 1 < self.max_children:
                            new_node = DrainNode()
                            cur_node.key_to_child_node[token] = new_node
                            cur_node = new_node
                        elif len(cur_node.key_to_child_node) + 1 == self.max_children:
                            new_node = DrainNode()
                            cur_node.key_to_child_node[self.param_str] = new_node
                            cur_node = new_node
                        else:
                            cur_node = cur_node.key_to_child_node[self.param_str]
            else:
                cur_node = cur_node.key_to_child_node[token]

            current_depth += 1

    def create_template(self, seq1: Sequence[str], seq2: Sequence[str]) -> list[str]:
        ret_val = list(seq2)
        for i, (token1, token2) in enumerate(zip(seq1, seq2)):
            if token1 != token2:
                ret_val[i] = self.param_str
        return ret_val

    def add_log_message(self, log_message: str) -> dict[str, Any]:
        content_tokens = self._prepare_tokens(log_message)
        match_cluster = self.tree_search(
            self.root_node, content_tokens, self.sim_th, include_params=False
        )
        prev_tokens: tuple[str, ...] | None = None

        if match_cluster is None:
            self.clusters_counter += 1
            cluster_id = self.clusters_counter
            match_cluster = LogCluster(content_tokens, cluster_id)
            self.id_to_cluster.set(cluster_id, match_cluster)
            self._add_seq_to_prefix_tree(self.root_node, match_cluster)
            change_type = "cluster_created"
        else:
            prev_tokens = match_cluster.log_template_tokens
            new_template_tokens = self.create_template(
                content_tokens, match_cluster.log_template_tokens
            )
            new_tuple = validate_non_empty_tokens(new_template_tokens, context="template")
            if new_tuple == match_cluster.log_template_tokens:
                change_type = "none"
            else:
                match_cluster.log_template_tokens = new_tuple
                change_type = "cluster_template_changed"
            match_cluster.size += 1
            self.id_to_cluster.touch(match_cluster.cluster_id)

        return {
            "change_type": change_type,
            "cluster_id": match_cluster.cluster_id,
            "cluster_size": match_cluster.size,
            "template_mined": match_cluster.get_template(),
            "template_tokens": match_cluster.log_template_tokens,
            "prev_template_tokens": prev_tokens,
            "cluster_count": len(self.id_to_cluster),
        }

    def _get_clusters_ids_for_seq_len(self, seq_len: int) -> list[int]:
        cur_node = self.root_node.key_to_child_node.get(str(seq_len))
        if cur_node is None:
            return []
        target: list[int] = []

        def _collect(node: DrainNode) -> None:
            target.extend(node.cluster_ids)
            for child in node.key_to_child_node.values():
                _collect(child)

        _collect(cur_node)
        return target

    def match(self, log_message: str, full_search_strategy: str = "never") -> LogCluster | None:
        if full_search_strategy not in ("always", "never", "fallback"):
            raise ValueError(f"Invalid full_search_strategy: {full_search_strategy!r}")
        content_tokens = self._prepare_tokens(log_message)
        required_sim_th = 1.0

        def _full_search() -> LogCluster | None:
            all_ids = self._get_clusters_ids_for_seq_len(len(content_tokens))
            return self.fast_match(all_ids, content_tokens, required_sim_th, include_params=True)

        if full_search_strategy == "always":
            return _full_search()

        match_cluster = self.tree_search(
            self.root_node, content_tokens, required_sim_th, include_params=True
        )
        if match_cluster is not None:
            return match_cluster

        if full_search_strategy == "never":
            return None

        return _full_search()

    def export_templates(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for cluster in self.id_to_cluster.values():
            tokens = validate_non_empty_tokens(cluster.log_template_tokens, context="template")
            out.append(
                {
                    "id": cluster.cluster_id,
                    "tokens": list(tokens),
                    "size": cluster.size,
                }
            )
        return out

    def export_tree(self) -> dict[str, dict[str, Any]]:
        if self.max_node_depth != 2:
            raise ValueError("export_tree requires depth=4 (max_node_depth=2)")
        tree: dict[str, dict[str, Any]] = {}
        for count_str, node in self.root_node.key_to_child_node.items():
            children: dict[str, list[int]] = {}
            for tok, ch in node.key_to_child_node.items():
                if not isinstance(tok, str) or tok == "":
                    raise ValueError("export_tree encountered empty routing token")
                children[tok] = list(ch.cluster_ids)
            tree[count_str] = {
                "ids": list(node.cluster_ids),
                "children": children,
            }
        return tree

    def to_dict(self) -> dict[str, Any]:
        return {
            "depth": self.depth,
            "sim_th": self.sim_th,
            "max_children": self.max_children,
            "max_clusters": self.max_clusters,
            "extra_delimiters": list(self.extra_delimiters),
            "param_str": self.param_str,
            "parametrize_numeric_tokens": self.parametrize_numeric_tokens,
            "masking_enabled": self.masking_enabled,
            "mask_rules": [list(pair) for pair in self.mask_rules],
            "clusters_counter": self.clusters_counter,
            "clusters": [c.to_dict() for c in self.id_to_cluster.values()],
            "root_node": self.root_node.to_dict(),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DrainMiner:
        miner = cls(
            sim_th=float(data.get("sim_th", 0.5)),
            depth=int(data.get("depth", 4)),
            max_children=int(data.get("max_children", 100)),
            max_clusters=data.get("max_clusters"),
            extra_delimiters=tuple(data.get("extra_delimiters", ())),
            param_str=str(data.get("param_str", "<*>")),
            parametrize_numeric_tokens=bool(data.get("parametrize_numeric_tokens", True)),
            masking_enabled=bool(data.get("masking_enabled", False)),
            mask_rules=[tuple(pair) for pair in data.get("mask_rules", DEFAULT_MASKING_RULES)],
        )
        miner.clusters_counter = int(data.get("clusters_counter", 0))
        for cdata in data.get("clusters", ()):
            cluster = LogCluster(
                cdata["tokens"],
                int(cdata["id"]),
                int(cdata.get("size", 1)),
            )
            miner.id_to_cluster.set(cluster.cluster_id, cluster)
        miner.root_node = DrainNode.from_dict(data.get("root_node", {}))
        return miner

    @classmethod
    def from_json(cls, payload: str) -> DrainMiner:
        return cls.from_dict(json.loads(payload))


class TreeMatcher:
    """Fast node-side Drain routing-tree matcher (supports Spike 002 id and t<id> key shapes)."""

    def __init__(
        self,
        templates: Sequence[dict[str, Any]],
        tree: dict[str, dict[str, Any]],
        *,
        param_str: str = "<*>",
        reverse_tie_break: bool = False,
    ) -> None:
        if not param_str or _WS_RE.search(param_str):
            raise ValueError("param_str must be a non-empty token without whitespace")
        self.param_str = param_str
        self.reverse_tie_break = reverse_tie_break
        self.tpl: dict[int | str, tuple[str, ...]] = {}

        for t in templates:
            tokens = validate_non_empty_tokens(t["tokens"], context="template")
            if "id" in t:
                ident: int | str = int(t["id"])
            elif "key" in t:
                ident = str(t["key"])
            else:
                raise ValueError("Template entry must contain 'id' or 'key'")
            self.tpl[ident] = tokens

        validated_tree: dict[str, dict[str, Any]] = {}
        for len_key, node in tree.items():
            if not isinstance(len_key, str) or not len_key.isdigit():
                raise ValueError(f"Tree length bucket key must be a digit string, got {len_key!r}")
            children = node.get("children", {})
            for tok in children:
                if not isinstance(tok, str) or tok == "" or _WS_RE.search(tok):
                    raise ValueError(f"Tree child key must be non-empty without whitespace, got {tok!r}")
            validated_tree[len_key] = {
                "ids": list(node.get("ids", ())),
                "children": {tok: list(ids) for tok, ids in children.items()},
            }
        self.tree = validated_tree

    def match(self, masked: str) -> int | str | None:
        toks = masked.split()
        n = len(toks)
        node = self.tree.get(str(n))
        if node is None:
            return None
        if n == 0:
            return node["ids"][0] if node["ids"] else None
        if n == 1:
            ids = node["ids"]
        else:
            children = node["children"]
            ids = children.get(toks[0])
            if ids is None:
                ids = children.get(self.param_str)
            if ids is None:
                return None

        best: int | str | None = None
        best_params = -1
        for cid in ids:
            tt = self.tpl.get(cid)
            if tt is None or len(tt) != n:
                continue
            params = 0
            ok = True
            for a, b in zip(tt, toks):
                if a == self.param_str:
                    params += 1
                elif a != b:
                    ok = False
                    break
            if not ok:
                continue
            if self.reverse_tie_break:
                if best is None or params < best_params:
                    best, best_params = cid, params
            else:
                if params > best_params:
                    best, best_params = cid, params
        return best
