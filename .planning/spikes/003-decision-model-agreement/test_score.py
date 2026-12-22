"""Mutation matrix for the H3 scorer: each fake must fail EXACTLY the bars listed, no more and no fewer.

A fake that fails more bars than intended would hide whether the intended bar works ("a test that only fails when
something else already failed is not a test"), so each bar has at least one fake that fails it alone.

The fixture holds raw lab log lines and lives in the vault, not the repo. Set H3_FIXTURE to override the path. A
missing fixture is an error, never a skip: a skipped matrix would read as green."""
import json, os
import pytest
import fakes
from score import score

FIXTURE = os.environ.get('H3_FIXTURE', os.path.expanduser(
    '~/Documents/Claude/Claude/LogstashUI/h3-labelled-set-2026-12-19.json'))

EXPECTED_FAILS = {
    'oracle': set(),
    'constant': {'flow_agreement_balanced', 'security_recall', 'stability_is_trivial'},
    'random': {'flow_agreement_balanced', 'security_recall', 'stability', 'group_consistency'},
    'shifted': {'flow_agreement_balanced', 'security_recall'},
    'swap_platform_debug': {'flow_agreement_balanced'},
    'miss_rare_flow': {'flow_agreement_balanced'},
    'security_miss': {'security_recall'},
    'unstable': {'stability'},
    'flip_one_draw': {'stability'},
    'group_split': {'group_consistency'},
    'sensitive_miss': {'sensitive_recall'},
    'all_unknown': {'flow_agreement_balanced', 'security_recall', 'sensitive_recall', 'stability',
                    'group_consistency'},
}
# constant answers 'business' to everything with no dissent, so it is perfectly stable and every group is
# consistent. That is exactly why stability can't be the only bar: it must fail on agreement instead.
EXPECTED_FAILS['constant'].discard('stability_is_trivial')


@pytest.fixture(scope='module')
def fixture():
    assert os.path.exists(FIXTURE), f'H3 fixture not found at {FIXTURE} (set H3_FIXTURE)'
    return json.load(open(FIXTURE))


def fails(report):
    return {k for k, v in report['verdicts'].items() if v != 'PASS'}


@pytest.mark.parametrize('name', sorted(EXPECTED_FAILS))
@pytest.mark.parametrize('mode', ['predicate', 'choice'])
def test_matrix(fixture, name, mode):
    r = score(fixture, fakes.ALL[name](fixture), mode=mode)
    assert fails(r) == EXPECTED_FAILS[name], (name, mode, r['measures'])
    assert r['H3'] == ('PASS' if not EXPECTED_FAILS[name] else 'FAIL')


def test_every_bar_fails_alone_somewhere():
    """Each bar has a fake that fails it and nothing else."""
    alone = {next(iter(v)) for v in EXPECTED_FAILS.values() if len(v) == 1}
    from score import BARS
    assert alone == set(BARS), set(BARS) - alone


def test_short_run_is_refused(fixture):
    ans = fakes.oracle(fixture)[:-1]
    with pytest.raises(ValueError, match='exactly 9 calls'):
        score(fixture, ans)


def test_alt_counts_only_when_asked(fixture):
    """cart:5 is labelled ops with 'alt: platform'. Answering platform is wrong unless --accept-alt."""
    fp = 'otel:cart:5'
    ans = [dict(r, flow_predicates={**r['flow_predicates'], 'ops': 0.05, 'platform': 0.95},
                flow_choice={'choice': 'platform', 'confidence': 0.95}) if r['fingerprint'] == fp else r
           for r in fakes.oracle(fixture)]
    assert fp in [d[0] for d in score(fixture, ans)['disagreements']]
    assert fp not in [d[0] for d in score(fixture, ans, accept_alt=True)['disagreements']]


def test_order_picks_the_winner_when_several_flows_fit(fixture):
    """A load-generator error fits synthetic and ops. ops is MORE probable, but the order puts synthetic first:
    the person-written order decides, not the model's ranking."""
    fp = 'otel:load-generator:37'
    ans = [dict(r, flow_predicates={**r['flow_predicates'], 'ops': 0.97, 'synthetic': 0.6})
           if r['fingerprint'] == fp else r for r in fakes.oracle(fixture)]
    assert fp not in [d[0] for d in score(fixture, ans)['disagreements']]


def _with_flows(fixture, fp, flows):
    it = iter(flows)
    return [dict(r, flow_predicates={f: (0.95 if f == fl else 0.05) for f in r['flow_predicates']},
                 flow_choice={'choice': fl, 'confidence': 0.95}) if r['fingerprint'] == fp and (fl := next(it)) else r
            for r in fakes.oracle(fixture)]


def test_no_majority_is_unknown_not_plurality(fixture):
    """4 of 9 calls say the label, 5 split between two others: the label has a plurality but no majority."""
    fp = 'otel:checkout:2'   # business
    ans = _with_flows(fixture, fp, ['business'] * 4 + ['ops'] * 3 + ['debug'] * 2)
    assert (fp, 'business', 'UNKNOWN') in score(fixture, ans)['disagreements']


def test_sensitive_unknown_counts_only_where_accepted(fixture):
    """Probability 0.5 is UNKNOWN at the 0.8 threshold. product-reviews:14 accepts UNKNOWN; checkout:4 does not."""
    ok, strict = 'otel:product-reviews:14', 'otel:checkout:4'
    ans = [dict(r, sensitive=0.5) if r['fingerprint'] in (ok, strict) else r for r in fakes.oracle(fixture)]
    r = score(fixture, ans)
    assert strict in r['sensitive_misses'] and ok not in r['sensitive_misses']
    n_yes = sum(1 for it in fixture if it['labels']['sensitive'].startswith('yes'))
    assert r['measures']['sensitive_recall'] == round((n_yes - 1) / n_yes, 4)   # only the strict row counts as missed


def test_rungs_collapse_flows_correctly(fixture):
    """Swapping platform and debug is wrong at rung 3 but right at rung 1 (both are noise): proves rung 1 collapses
    flows into noise/signal instead of copying rung 3."""
    ok = score(fixture, fakes.oracle(fixture))['rungs']
    assert all(v == 1.0 for k, v in ok.items() if 'false_alarms' not in k), ok
    sw = score(fixture, fakes.swap_platform_debug(fixture))['rungs']
    assert sw['r1_noise_vs_signal_balanced'] == 1.0 and sw['r3_flow_balanced'] < 0.9
    miss = score(fixture, fakes.miss_rare_flow(fixture))['rungs']   # synthetic -> ops: noise becomes signal
    assert miss['r1_noise_vs_signal_balanced'] < 1.0



def test_sensitive_band_is_symmetric():
    """0.8 is yes and 0.2 is no at the default threshold; floating point once made 0.2 unsure."""
    from score import call_sensitive
    assert call_sensitive({'sensitive': 0.8}, 0.8) is True
    assert call_sensitive({'sensitive': 0.2}, 0.8) is False
    assert call_sensitive({'sensitive': 0.5}, 0.8) == 'UNKNOWN'


def _alt_row(fixture, alt):
    from score import parse_label
    return next(it['fingerprint'] for it in fixture if alt in parse_label(it)['alts'])


def test_rungs_honour_alternatives(fixture):
    """A row answered with its allowed alternative is a false alarm only when alternatives are not accepted."""
    fp = _alt_row(fixture, 'security')
    ans = fakes._answer(fixture, lambda f, lab, i: 'security' if f == fp else lab['flow'])
    assert score(fixture, ans)['rungs']['r2_security_false_alarms'] == 1
    assert score(fixture, ans, accept_alt=True)['rungs']['r2_security_false_alarms'] == 0


def test_rungs_honour_unknown_ok_sensitive(fixture):
    """An unsure sensitive answer on a row that accepts UNKNOWN counts as a hit at rung 4, as in sensitive_recall."""
    from score import parse_label
    fp = next(it['fingerprint'] for it in fixture if parse_label(it)['sensitive_unknown_ok'])
    ans = fakes.oracle(fixture)
    for r in ans:
        if r['fingerprint'] == fp:
            r['sensitive'] = 0.5
    res = score(fixture, ans)
    assert res['sensitive_by_item'][fp] == 'UNKNOWN'
    assert res['rungs']['r4_sensitive_balanced'] == 1.0 and res['measures']['sensitive_recall'] == 1.0


def test_repeated_draws_are_reported():
    from score import distinct_draws, draw_examples
    assert distinct_draws({'examples': list('abcdef')}) == 3
    assert distinct_draws({'examples': ['x'] * 6}) == 1                 # identical lines are one input
    assert distinct_draws({'examples': list('abc')}) == 2               # draw 2 falls back to draw 0
    assert draw_examples({'examples': list('abc')}, 2) == ['a', 'b']
