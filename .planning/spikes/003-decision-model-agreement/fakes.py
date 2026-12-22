"""Fake answerers for the H3 scorer. Each writes answers in the same shape run_eis.py will, so it goes through the
same scoring path as the real model.

oracle answers the labels exactly, and must PASS: a scorer that fails everything proves nothing either. Every other
fake breaks one thing and must fail exactly the bars that thing should fail (test_score.py)."""
import random
from score import FLOW_ORDER, GROUPS_SAME_MEANING, parse_label

DRAWS, RUNS = 3, 3


def _rec(fp, d, r, flow, sensitive_yes, conf=0.95):
    # Flows that don't fit stay low whatever conf is: with 1 - conf, a low-confidence answer would make every other
    # flow clear the threshold, and the first in the order would win (the first all_unknown run did exactly that).
    preds = {f: (conf if f == flow else 0.05) for f in FLOW_ORDER}
    return {'fingerprint': fp, 'draw': d, 'run': r, 'flow_predicates': preds,
            'flow_choice': {'choice': flow, 'confidence': conf},
            'sensitive': conf if sensitive_yes else 1 - conf, 'sensitive_where': None}


def _answer(fixture, flow_for, sens_for=None, conf_for=None):
    """flow_for(fp, label, call_index) -> flow. sens_for(fp, label) -> bool. conf_for(fp) -> confidence."""
    out = []
    for it in fixture:
        fp, lab = it['fingerprint'], parse_label(it)
        for i in range(DRAWS * RUNS):
            s = sens_for(fp, lab) if sens_for else lab['sensitive']
            c = conf_for(fp) if conf_for else 0.95
            out.append(_rec(fp, i // RUNS, i % RUNS, flow_for(fp, lab, i), s, c))
    return out


def _pick(fixture, pred, n, exclude=()):
    """First n fingerprints (fixture order, so deterministic) whose parsed label satisfies pred."""
    fps = [it['fingerprint'] for it in fixture if pred(parse_label(it)) and it['fingerprint'] not in exclude]
    assert len(fps) >= n, f'fixture has only {len(fps)} rows for this mutant, needs {n}'
    return set(fps[:n])


def oracle(fx):
    return _answer(fx, lambda fp, lab, i: lab['flow'])


def constant(fx):
    return _answer(fx, lambda fp, lab, i: 'business')


def random_answers(fx, seed=1):
    rng = random.Random(seed)
    return _answer(fx, lambda fp, lab, i: rng.choice(FLOW_ORDER))


def shifted(fx):
    return _answer(fx, lambda fp, lab, i: FLOW_ORDER[(FLOW_ORDER.index(lab['flow']) + 1) % len(FLOW_ORDER)])


def swap_platform_debug(fx):
    """Agreement alone: two whole flows swapped. Groups stay internally consistent, security is untouched."""
    sw = {'platform': 'debug', 'debug': 'platform'}
    return _answer(fx, lambda fp, lab, i: sw.get(lab['flow'], lab['flow']))


def miss_rare_flow(fx):
    """Balanced agreement alone: every synthetic row (5 of 64) filed as ops. Raw agreement is 92% and would pass;
    averaged per flow it is 86%. This is the case per-flow averaging exists for."""
    return _answer(fx, lambda fp, lab, i: 'ops' if lab['flow'] == 'synthetic' else lab['flow'])


def security_miss(fx):
    """security_recall alone: one ungrouped security row filed as ops. Balanced agreement drops by 1/70 only."""
    hit = _pick(fx, lambda l: l['flow'] == 'security' and l['group'] is None, 1)
    return _answer(fx, lambda fp, lab, i: 'ops' if fp in hit else lab['flow'])


def unstable(fx):
    """stability alone: 4 ungrouped, non-security rows get one dissenting call in 9. Majorities are unchanged."""
    hit = _pick(fx, lambda l: l['group'] is None and l['flow'] not in ('security', 'debug'), 4)
    return _answer(fx, lambda fp, lab, i: ('debug' if (fp in hit and i == 0) else lab['flow']))


def group_split(fx):
    """group_consistency alone: one member of S1 answered ops while its siblings say access."""
    hit = _pick(fx, lambda l: l['group'] == 'S1', 1)
    return _answer(fx, lambda fp, lab, i: 'ops' if fp in hit else lab['flow'])


def sensitive_miss(fx):
    """sensitive_recall alone: 2 rows that carry sensitive data answered no (22/24 < 95%)."""
    hit = _pick(fx, lambda l: l['sensitive'] and not l['sensitive_unknown_ok'], 2)
    return _answer(fx, lambda fp, lab, i: lab['flow'], sens_for=lambda fp, lab: False if fp in hit else lab['sensitive'])


def all_unknown(fx):
    """Every probability under the threshold: everything UNKNOWN. Must fail, not pass as 'consistent'."""
    return _answer(fx, lambda fp, lab, i: lab['flow'], conf_for=lambda fp: 0.3)


def flip_one_draw(fx):
    """A whole draw (3 of 9 calls) disagrees on 4 rows: majority (6/9) still right, so only stability fails."""
    hit = _pick(fx, lambda l: l['group'] is None and l['flow'] not in ('security', 'debug'), 4)
    return _answer(fx, lambda fp, lab, i: ('debug' if (fp in hit and i // RUNS == 0) else lab['flow']))


ALL = {
    'oracle': oracle, 'constant': constant, 'random': random_answers, 'shifted': shifted,
    'swap_platform_debug': swap_platform_debug, 'miss_rare_flow': miss_rare_flow, 'security_miss': security_miss, 'unstable': unstable,
    'flip_one_draw': flip_one_draw, 'group_split': group_split, 'sensitive_miss': sensitive_miss,
    'all_unknown': all_unknown,
}
assert set(GROUPS_SAME_MEANING) >= {'S1'}
