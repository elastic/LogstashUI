#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Linear-time declarative AST validator and evaluator (D-13, D-14)."""

from __future__ import annotations

import math
from typing import Any

from PipelineManager.decision_layer.fingerprint import MISSING as _MISSING, get_nested_value

_MAX_AST_DEPTH = 64

_BOOLEAN_OPS = frozenset({"all", "any", "not"})
_NUMERIC_OPS = frozenset({"gt", "gte", "lt", "lte"})
_STRING_OPS = frozenset({"prefix", "suffix", "contains"})
_ALL_OPS = _BOOLEAN_OPS | _NUMERIC_OPS | _STRING_OPS | frozenset(
    {"eq", "neq", "in", "exists", "byte_len"}
)


def _is_number(val: Any) -> bool:
    if isinstance(val, bool):
        return False
    if isinstance(val, int):
        return True
    if isinstance(val, float):
        return math.isfinite(val)
    return False


def _strict_equal(left: Any, right: Any) -> bool:
    if type(left) is bool or type(right) is bool:
        return type(left) is type(right) and left is right
    if _is_number(left) and _is_number(right):
        return left == right
    if type(left) is not type(right):
        return False
    return left == right


def validate_ast(node: dict[str, Any] | None, *, _depth: int = 0) -> None:
    """Validate that an AST uses only bounded linear-time operators (no regex, no eval)."""
    if node is None:
        return
    if _depth > _MAX_AST_DEPTH:
        raise ValueError(f"AST depth exceeds maximum {_MAX_AST_DEPTH}")
    if not isinstance(node, dict):
        raise ValueError(f"AST node must be a dict or None, got {type(node).__name__}")

    op = node.get("op")
    if op not in _ALL_OPS:
        raise ValueError(f"Unsupported AST operator: {op!r}")

    if op in ("all", "any"):
        args = node.get("args")
        if not isinstance(args, list):
            raise ValueError(f"AST operator {op!r} requires a list 'args'")
        for child in args:
            validate_ast(child, _depth=_depth + 1)
        return

    if op == "not":
        if "arg" not in node or node["arg"] is None:
            raise ValueError("AST operator 'not' requires non-null 'arg'")
        validate_ast(node["arg"], _depth=_depth + 1)
        return

    field = node.get("field")
    if not isinstance(field, str) or not field.strip():
        raise ValueError(f"AST operator {op!r} requires a non-empty string 'field'")

    if op == "exists":
        return

    if op == "in":
        values = node.get("values", node.get("value"))
        if not isinstance(values, (list, tuple)):
            raise ValueError("AST operator 'in' requires a list 'values'")
        return

    if op in _NUMERIC_OPS:
        if not _is_number(node.get("value")):
            raise ValueError(f"AST operator {op!r} requires a finite numeric 'value'")
        return

    if op in _STRING_OPS:
        if not isinstance(node.get("value"), str):
            raise ValueError(f"AST operator {op!r} requires a string 'value'")
        return

    if op in ("eq", "neq"):
        if "value" not in node:
            raise ValueError(f"AST operator {op!r} requires 'value'")
        return

    if op == "byte_len":
        bound_keys = ("min", "max", "eq", "gt", "gte", "lt", "lte")
        present = [k for k in bound_keys if k in node]
        if not present:
            raise ValueError(
                "AST operator 'byte_len' requires at least one bound (min, max, eq, gt, gte, lt, lte)"
            )
        for k in present:
            if not _is_number(node[k]):
                raise ValueError(f"AST 'byte_len' bound {k!r} must be numeric")


def eval_ast(node: dict[str, Any] | None, event: dict[str, Any]) -> bool:
    """Evaluate a linear-time AST against an event without mutating or raising on mismatches (D-13, D-14)."""
    if node is None:
        return True
    if not isinstance(node, dict) or not isinstance(event, dict):
        return False

    op = node.get("op")
    if op == "all":
        args = node.get("args")
        if not isinstance(args, list):
            return False
        return all(eval_ast(child, event) for child in args)

    if op == "any":
        args = node.get("args")
        if not isinstance(args, list):
            return False
        return any(eval_ast(child, event) for child in args)

    if op == "not":
        arg = node.get("arg")
        if arg is None:
            return False
        return not eval_ast(arg, event)

    field = node.get("field")
    if not isinstance(field, str) or not field:
        return False

    val = get_nested_value(event, field)
    if op == "exists":
        return val is not _MISSING and val is not None

    if val is _MISSING or val is None:
        return False

    if op == "eq":
        return _strict_equal(val, node.get("value"))

    if op == "neq":
        return not _strict_equal(val, node.get("value"))

    if op == "in":
        values = node.get("values", node.get("value"))
        if not isinstance(values, (list, tuple)):
            return False
        return any(_strict_equal(val, item) for item in values)

    if op in _NUMERIC_OPS:
        target = node.get("value")
        if not _is_number(val) or not _is_number(target):
            return False
        if op == "gt":
            return val > target
        if op == "gte":
            return val >= target
        if op == "lt":
            return val < target
        if op == "lte":
            return val <= target

    if op in _STRING_OPS:
        target = node.get("value")
        if not isinstance(val, str) or not isinstance(target, str):
            return False
        if op == "prefix":
            return val.startswith(target)
        if op == "suffix":
            return val.endswith(target)
        if op == "contains":
            return target in val

    if op == "byte_len":
        if not isinstance(val, str):
            return False
        blen = len(val.encode("utf-8"))
        for key, fn in (
            ("min", lambda b, t: b >= t),
            ("gte", lambda b, t: b >= t),
            ("gt", lambda b, t: b > t),
            ("max", lambda b, t: b <= t),
            ("lte", lambda b, t: b <= t),
            ("lt", lambda b, t: b < t),
            ("eq", lambda b, t: b == t),
        ):
            if key in node:
                bound = node[key]
                if not _is_number(bound) or not fn(blen, bound):
                    return False
        return True

    return False


def resolve_winning_flow(
    bindings: list[dict[str, Any]],
    flows: dict[str, dict[str, Any]],
    event: dict[str, Any],
) -> dict[str, Any] | None:
    """Resolve the single winning flow row for a fingerprint's ordered conditional bindings (D-01, D-14)."""
    for binding in bindings:
        when_ast = binding.get("when")
        if when_ast is None or eval_ast(when_ast, event):
            flow_id = binding.get("flow")
            return flows.get(flow_id)
    return None
