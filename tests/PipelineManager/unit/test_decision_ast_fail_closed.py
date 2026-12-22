#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""D-14 fail-closed condition semantics (review finding I6, 2026-12-21).

A missing field or a type mismatch is *unknown*, never a match, and stays unknown under ``not``.
These cases are the ones a destructive flow (drop, redact) must not fire on.
"""

import pytest

from PipelineManager.decision_layer.ast_eval import eval_ast, resolve_winning_flow, validate_ast

EVENT = {"code": 503, "s": "1", "flag": True, "attributes": {"user.email": "a@b.c", "n": 7}}


@pytest.mark.parametrize(
    "node",
    [
        {"op": "neq", "field": "s", "value": 1},  # str vs int: mismatch
        {"op": "neq", "field": "code", "value": "503"},  # int vs str: mismatch
        {"op": "neq", "field": "flag", "value": 1},  # bool vs int: mismatch
        {"op": "neq", "field": "missing", "value": 1},  # missing field
        {"op": "not", "arg": {"op": "eq", "field": "missing", "value": 1}},
        {"op": "not", "arg": {"op": "eq", "field": "s", "value": 1}},
        {"op": "not", "arg": {"op": "gte", "field": "s", "value": 500}},
        {"op": "not", "arg": {"op": "prefix", "field": "code", "value": "5"}},
        {"op": "not", "arg": {"op": "in", "field": "s", "values": [1, 2]}},
        {"op": "not", "arg": {"op": "byte_len", "field": "code", "max": 3}},
        {"op": "not", "arg": {"op": "all", "args": [{"op": "eq", "field": "missing", "value": 1}]}},
        {"op": "any", "args": [{"op": "neq", "field": "missing", "value": 1}]},
    ],
)
def test_unknown_is_never_a_match(node):
    validate_ast(node)
    assert eval_ast(node, EVENT) is False


@pytest.mark.parametrize(
    "node,expected",
    [
        ({"op": "neq", "field": "code", "value": 500}, True),
        ({"op": "neq", "field": "code", "value": 503.0}, False),  # int and float compare as numbers
        ({"op": "not", "arg": {"op": "eq", "field": "code", "value": 500}}, True),
        ({"op": "not", "arg": {"op": "exists", "field": "missing"}}, True),  # exists is never unknown
        # any: a definite True wins over an unknown sibling
        ({"op": "any", "args": [{"op": "eq", "field": "missing", "value": 1},
                                {"op": "gte", "field": "code", "value": 500}]}, True),
        # all: a definite False wins over an unknown sibling, and not of that is a definite True
        ({"op": "not", "arg": {"op": "all", "args": [{"op": "eq", "field": "missing", "value": 1},
                                                     {"op": "lt", "field": "code", "value": 500}]}}, True),
        ({"op": "in", "field": "s", "values": [1, "1"]}, True),
        ({"op": "in", "field": "s", "values": [1, "2"]}, False),
        ({"op": "eq", "field": "attributes.user.email", "value": "a@b.c"}, True),
    ],
)
def test_definite_results_are_unchanged(node, expected):
    validate_ast(node)
    assert eval_ast(node, EVENT) is expected


@pytest.mark.parametrize(
    "node",
    [
        {"op": "any", "args": [None]},
        {"op": "all", "args": []},
        {"op": "any", "args": []},
        {"op": "all", "args": ["x"]},
        {"op": "not", "arg": None},
        {"op": "not", "args": [{"op": "exists", "field": "s"}]},
    ],
)
def test_validate_rejects_null_empty_and_malformed_children(node):
    with pytest.raises(ValueError):
        validate_ast(node)


def test_deep_unvalidated_nesting_is_no_match_not_recursion_error():
    node = {"op": "exists", "field": "s"}
    for _ in range(2000):
        node = {"op": "not", "arg": {"op": "not", "arg": node}}
    assert eval_ast(node, EVENT) is False


def test_resolve_skips_a_binding_whose_flow_row_is_missing():
    flows = {"keep": {"flow": "keep"}}
    bindings = [{"flow": "gone", "when": None}, {"flow": "keep", "when": None}]
    assert resolve_winning_flow(bindings, flows, EVENT) == {"flow": "keep"}


@pytest.mark.parametrize(
    "node",
    [
        {"op": "eq", "field": "a", "value": [True]},
        {"op": "neq", "field": "a", "value": {"k": 1}},
        {"op": "in", "field": "a", "values": ["x", [1]]},
        {"op": "eq", "field": "a", "value": float("nan")},
    ],
)
def test_validate_refuses_container_and_non_finite_targets(node):
    """Python and Ruby compare containers differently, so a container target is refused."""
    with pytest.raises(ValueError):
        validate_ast(node)


def test_validate_accepts_scalar_targets():
    for v in ("s", 3, 2.5, True, None):
        validate_ast({"op": "eq", "field": "a", "value": v})
    validate_ast({"op": "in", "field": "a", "values": ["x", 1, False, None]})
