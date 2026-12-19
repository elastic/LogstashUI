"""compare.py --rows must show strict and +alt flows for both styles, and sensitive counts from score.py's rule."""
import io, json, os, contextlib
import pytest
import fakes, compare
from score import score, parse_label

FIXTURE = os.environ.get('H3_FIXTURE', os.path.expanduser(
    '~/Documents/Claude/Claude/LogstashUI/h3-labelled-set-2026-12-19.json'))


@pytest.fixture(scope='module')
def fixture():
    assert os.path.exists(FIXTURE), f'H3 fixture not found at {FIXTURE} (set H3_FIXTURE)'
    return json.load(open(FIXTURE))


def row(fixture, answers):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        compare.summary(fixture, {'m': answers})
    return buf.getvalue().splitlines()[1].split()


def test_strict_and_alt_are_both_shown(fixture):
    alt_fp = next(it['fingerprint'] for it in fixture if 'security' in parse_label(it)['alts'])
    ans = fakes._answer(fixture, lambda f, lab, i: 'security' if f == alt_fp else lab['flow'])
    cols = row(fixture, ans)
    strict = f"{score(fixture, ans, 'predicate')['measures']['flow_agreement_balanced']:.0%}"
    alt = f"{score(fixture, ans, 'predicate', accept_alt=True)['measures']['flow_agreement_balanced']:.0%}"
    assert strict != alt
    assert cols[1].split('/')[0] == strict and cols[2].split('/')[0] == alt


def test_sensitive_counts_use_the_scorer(fixture):
    """A row answered exactly 0.2 is 'no' by the scorer's rule; the table must say so."""
    fp = next(it['fingerprint'] for it in fixture if not parse_label(it)['sensitive'])
    ans = fakes.oracle(fixture)
    for r in ans:
        if r['fingerprint'] == fp:
            r['sensitive'] = 0.2
    res = score(fixture, ans)
    clean = [it for it in fixture if it['labels']['sensitive'] == 'no']
    expect = f"{sum(res['sensitive_by_item'][it['fingerprint']] is True for it in clean)}/" \
             f"{sum(res['sensitive_by_item'][it['fingerprint']] == 'UNKNOWN' for it in clean)}/" \
             f"{sum(res['sensitive_by_item'][it['fingerprint']] is False for it in clean)}"
    assert row(fixture, ans)[7] == expect == f'0/0/{len(clean)}'
