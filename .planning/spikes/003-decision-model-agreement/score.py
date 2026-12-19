#!/usr/bin/env python3
"""H3 scorer: does the decision model put each kind of event in the right flow, the same way every time?

Inputs
  fixture  JSON list (vault: LogstashUI/h3-labelled-set-2026-12-19.json). Per fingerprint:
           labels.flow       e.g. "ops", or "access [value: http_status]"
           labels.sensitive  "no" or "yes:<where>"
           group             sibling group id (S1..S5, P1, P2) or null
           note              may contain "alt: <flow>" and "UNKNOWN acceptable for sensitive"
  answers  JSONL, one record per model call (fingerprint x draw x run), in the shape run_eis.py will write
           from the EIS decision response:
           {"fingerprint", "draw", "run",
            "flow_predicates": {flow: probability},          # one predicate question per flow
            "flow_choice": {"choice", "confidence"},          # one choice question over all flows
            "sensitive": probability,
            "sensitive_where": {"choice", "confidence"} | null}

Per call, the final flow is the first flow in FLOW_ORDER whose predicate probability is >= the threshold (mode
"predicate"), or the choice if its confidence is >= the threshold (mode "choice"); otherwise UNKNOWN. Per
fingerprint, the answer is the majority of its calls (more than half), else UNKNOWN.

Exit code 0 = every bar passes, 1 = at least one fails. UNKNOWN never counts as agreeing, except where a row
accepts it.
"""
import argparse, json, re, sys
from collections import Counter, defaultdict

FLOW_ORDER = ['security', 'synthetic', 'ops', 'business', 'access', 'platform', 'debug']
UNKNOWN = 'UNKNOWN'
GROUPS_SAME_MEANING = ('S1', 'S2', 'S3', 'S4', 'S5', 'P2')   # P1 is a failure and its recovery, not one meaning

BARS = {   # name -> (threshold, higher_is_better)
    'flow_agreement_balanced': 0.90,
    'security_recall': 1.00,
    'sensitive_recall': 0.95,
    'stability': 0.95,
    'group_consistency': 1.00,
}


def parse_label(item):
    flow_label = item['labels']['flow']
    flow = flow_label.split(' ')[0]
    if flow not in FLOW_ORDER:
        raise ValueError(f"{item['fingerprint']}: unknown flow label {flow_label!r}")
    m = re.search(r'\[value: ([^\]]+)\]', flow_label)
    alts = set(re.findall(r'alt(?: class)?: (\w+)', item.get('note') or '')) & set(FLOW_ORDER)
    sens = item['labels']['sensitive']
    if not (sens == 'no' or sens.startswith('yes')):
        raise ValueError(f"{item['fingerprint']}: bad sensitive label {sens!r}")
    return {
        'flow': flow, 'value_field': m.group(1) if m else None, 'alts': alts,
        'sensitive': sens.startswith('yes'),
        'sensitive_unknown_ok': 'UNKNOWN acceptable for sensitive' in (item.get('note') or ''),
        'group': item.get('group'),
    }


DRAWS = 3


def draw_examples(item, draw):
    """The example lines sent for one draw (run_eis.py uses this). Fewer than 6 examples means draws repeat."""
    ex = item.get('examples') or []
    return ex[2 * draw: 2 * draw + 2] or ex[:2]


def distinct_draws(item):
    return len({tuple(draw_examples(item, d)) for d in range(DRAWS)})


def call_flow(rec, mode, thr):
    if mode == 'predicate':
        preds = rec['flow_predicates']
        for f in FLOW_ORDER:                      # the person-written order picks the winner among the flows that fit
            if preds.get(f, 0.0) >= thr:
                return f
        return UNKNOWN
    c = rec['flow_choice']
    return c['choice'] if c['confidence'] >= thr else UNKNOWN


def call_sensitive(rec, thr):
    p = rec['sensitive']
    if p >= thr:
        return True
    if p <= round(1 - thr, 9):        # 1 - 0.8 is 0.19999999999999996: without rounding, 0.2 would be unsure
        return False
    return UNKNOWN


def majority(values):
    v, n = Counter(values).most_common(1)[0]
    return v if n * 2 > len(values) else UNKNOWN


NOISE = {'debug', 'platform', 'synthetic'}   # rung 1: flows that would leave Elasticsearch


def _balanced(pairs):
    """pairs: (label_class, predicted_class). Recall per label class, averaged. Wrong or UNKNOWN = miss."""
    by = defaultdict(list)
    for lab, pred in pairs:
        by[lab].append(lab == pred)
    return round(sum(sum(v) / len(v) for v in by.values()) / len(by), 4) if by else None


def _rungs(per_item):
    """Exploratory: how far up the ladder the answers hold. Not pass/fail bars; the H3 verdict is unchanged.
    The same row rules as the measures apply: an accepted alternative counts as the label (only with accept_alt),
    and UNKNOWN counts as a hit where the row accepts it for sensitive data."""
    def cls(f):
        return UNKNOWN if f == UNKNOWN else ('noise' if f in NOISE else 'signal')
    def eff(r):                       # the flow as scored: an accepted answer counts as the label
        return r['label'] if r['correct'] else r['final']
    def eff_sens(r):
        ok = r['sensitive_final'] == UNKNOWN and r['sensitive_unknown_ok'] and r['sensitive_label']
        return True if ok else r['sensitive_final']
    rows = list(per_item.items())
    out = {
        'r1_noise_vs_signal_balanced': _balanced((cls(r['label']), cls(eff(r))) for _, r in rows),
        'r2_security_recall': _balanced(('security', eff(r)) for _, r in rows if r['label'] == 'security'),
        'r2_security_false_alarms': sum(r['final'] == 'security' and not r['correct'] for _, r in rows),
        'r3_flow_balanced': _balanced((r['label'], eff(r)) for _, r in rows),
        'r4_sensitive_balanced': _balanced((r['sensitive_label'], eff_sens(r)) for _, r in rows),
        'r4_sensitive_false_alarms': sum(r['sensitive_final'] is True and not r['sensitive_label'] for _, r in rows),
    }
    for src in sorted({fp.split(':')[0] for fp, _ in rows}):   # rung 7: does it hold per input type?
        out[f'r7_flow_balanced_{src}'] = _balanced((r['label'], eff(r)) for fp, r in rows if fp.startswith(src + ':'))
    return out


def score(fixture, answers, mode='predicate', thr=0.5, sens_thr=0.8, accept_alt=False, expected_calls=9):
    labels = {it['fingerprint']: parse_label(it) for it in fixture}
    calls = defaultdict(list)
    for rec in answers:
        if rec['fingerprint'] not in labels:
            raise ValueError(f"answer for unknown fingerprint {rec['fingerprint']}")
        calls[rec['fingerprint']].append(rec)
    missing = [fp for fp in labels if len(calls[fp]) != expected_calls]
    if missing:   # a short run is not a result: never score it as if it were complete
        raise ValueError(f'{len(missing)} fingerprints without exactly {expected_calls} calls, e.g. {missing[:3]}')

    per_item = {}
    for fp, lab in labels.items():
        flows = [call_flow(r, mode, thr) for r in calls[fp]]
        sens = [call_sensitive(r, sens_thr) for r in calls[fp]]
        final = majority(flows)
        ok_set = {lab['flow']} | (lab['alts'] if accept_alt else set())
        per_item[fp] = {
            'label': lab['flow'], 'final': final, 'correct': final in ok_set,
            'stable': len(set(flows)) == 1 and flows[0] != UNKNOWN,
            'sensitive_label': lab['sensitive'], 'sensitive_final': majority(sens),
            'sensitive_unknown_ok': lab['sensitive_unknown_ok'], 'group': lab['group'],
        }

    by_flow = defaultdict(list)
    for r in per_item.values():
        by_flow[r['label']].append(r['correct'])
    recall = {f: sum(v) / len(v) for f, v in by_flow.items()}
    # one definition of a sensitive hit, used by both the measure and the list of misses
    sens_hit = {fp: r['sensitive_final'] is True or (r['sensitive_final'] == UNKNOWN and r['sensitive_unknown_ok'])
                for fp, r in per_item.items() if r['sensitive_label']}
    groups = defaultdict(list)
    for r in per_item.values():
        if r['group'] in GROUPS_SAME_MEANING:
            groups[r['group']].append(r['final'])
    consistent = {g: len(set(v)) == 1 and v[0] != UNKNOWN for g, v in groups.items()}

    measures = {
        'flow_agreement_balanced': sum(recall.values()) / len(recall),
        'security_recall': recall.get('security'),
        'sensitive_recall': sum(sens_hit.values()) / len(sens_hit) if sens_hit else None,
        'stability': sum(r['stable'] for r in per_item.values()) / len(per_item),
        'group_consistency': sum(consistent.values()) / len(consistent) if consistent else None,
    }
    verdicts = {}
    rungs = _rungs(per_item)
    for k, bar in BARS.items():
        v = measures[k]
        verdicts[k] = 'UNKNOWN' if v is None else ('PASS' if v >= bar - 1e-12 else 'FAIL')
    return {
        'mode': mode, 'threshold': thr, 'accept_alt': accept_alt, 'items': len(per_item),
        'measures': {k: (round(v, 4) if v is not None else None) for k, v in measures.items()},
        'bars': BARS, 'verdicts': verdicts,
        'H3': 'PASS' if all(v == 'PASS' for v in verdicts.values()) else 'FAIL',
        'rungs': rungs,
        'recall_by_flow': {f: round(v, 4) for f, v in sorted(recall.items())},
        'unknown_rate': round(sum(r['final'] == UNKNOWN for r in per_item.values()) / len(per_item), 4),
        'groups': consistent,
        'disagreements': sorted((fp, r['label'], r['final']) for fp, r in per_item.items() if not r['correct']),
        'sensitive_misses': sorted(fp for fp, hit in sens_hit.items() if not hit),
        'sensitive_by_item': {fp: r['sensitive_final'] for fp, r in per_item.items()},
        # stability on these rows is weaker evidence: fewer than 3 distinct example pairs were sent
        'repeated_draw_rows': {it['fingerprint']: distinct_draws(it) for it in fixture if distinct_draws(it) < DRAWS},
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('fixture'); ap.add_argument('answers')
    ap.add_argument('--mode', choices=['predicate', 'choice'], default='predicate')
    ap.add_argument('--threshold', type=float, default=0.5)
    ap.add_argument('--sensitive-threshold', type=float, default=0.8,
                    help='yes at >= t, no at <= 1 - t, UNKNOWN between (the draft\'s sensitive-data question uses 0.8)')
    ap.add_argument('--accept-alt', action='store_true', help='count a row\'s "alt:" flow as correct (only once MA agrees)')
    ap.add_argument('--out')
    a = ap.parse_args()
    fixture = json.load(open(a.fixture))
    answers = [json.loads(l) for l in open(a.answers) if l.strip()]
    r = score(fixture, answers, a.mode, a.threshold, a.sensitive_threshold, accept_alt=a.accept_alt)
    s = json.dumps(r, indent=1)
    if a.out:
        open(a.out, 'w').write(s)
    print(s)
    sys.exit(0 if r['H3'] == 'PASS' else 1)


if __name__ == '__main__':
    main()
