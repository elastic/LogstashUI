"""Tests for the chat-reply parser: a malformed or out-of-range reply must be rejected, never filled in."""
import math, sys, types
import pytest

sys.modules.setdefault('es', types.SimpleNamespace(ES='http://unused', KEY='unused'))   # no key needed to parse
import run_eis  # noqa: E402
from run_eis import FLOWS, parse_chat, to_answer  # noqa: E402


def reply(**over):
    j = {'flows': {f: 0.1 for f in FLOWS}, 'flow': 'ops', 'flow_confidence': 0.9, 'sensitive': 0.2}
    j['flows']['ops'] = 0.9
    j.update(over)
    return j


def text(j):
    import json
    return json.dumps(j)


def test_plain_reply_parses():
    a = to_answer('fp', 0, 0, parse_chat(text(reply())))
    assert a['flow_choice'] == {'choice': 'ops', 'confidence': 0.9}
    assert a['flow_predicates']['ops'] == 0.9 and a['sensitive'] == 0.2


def test_chat_reply_has_no_choice_distribution():
    assert to_answer('fp', 0, 0, parse_chat(text(reply())))['flow_choice_probabilities'] is None


@pytest.mark.parametrize('wrap', ['```json\n{}\n```', 'Here is the answer:\n{}\nDone.'])
def test_fenced_or_prose_wrapped_reply_parses(wrap):
    assert parse_chat(wrap.replace('{}', text(reply())))['decision']['answers']['flow']['choice'] == 'ops'


def test_missing_flow_is_rejected():
    j = reply(); del j['flows']['debug']
    with pytest.raises(KeyError):
        parse_chat(text(j))


def test_unknown_flow_is_rejected():
    with pytest.raises(ValueError, match='unknown flow'):
        parse_chat(text(reply(flow='archive')))


@pytest.mark.parametrize('field,value', [('sensitive', 85), ('flow_confidence', -0.1), ('sensitive', math.nan)])
def test_out_of_range_probability_is_rejected(field, value):
    with pytest.raises(ValueError, match='out of range'):
        parse_chat(text(reply(**{field: value})))


def test_out_of_range_flow_probability_is_rejected():
    j = reply(); j['flows']['ops'] = 95
    with pytest.raises(ValueError, match='out of range'):
        parse_chat(text(j))
