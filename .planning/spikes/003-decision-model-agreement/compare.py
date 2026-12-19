#!/usr/bin/env python3
"""Compare several models' H3 answers side by side (exploratory; the H3 verdict is score.py's).

  python compare.py <fixture.json> name=answers.jsonl [name=answers.jsonl ...] [--rows]

--rows prints one row per model instead of the side-by-side table: flows for BOTH question styles, strict and with
alternatives accepted. Alternatives are Claude's draft and unapproved until MA reviews them, so strict is the figure
to read. Sensitive yes/unsure/no is score.py's own per-row answer (majority of calls at its threshold).

Prints, per model and question style: the rung measures, then security when EITHER style says security, the
sensitive-data answers split by label (yes / unsure / no), how much identical calls vary, and the misses every run
shares (alternatives accepted)."""
import json, statistics as st, sys
from collections import defaultdict
from score import score, FLOW_ORDER

MODES = ('predicate', 'choice')


def load(path):
    return [json.loads(l) for l in open(path) if l.strip()]


def sens_split(result, fixture):
    """score.py's per-row sensitive answers, counted on rows labelled yes and rows labelled no."""
    by = result['sensitive_by_item']
    def count(rows):
        v = [by[it['fingerprint']] for it in rows]
        return f"{sum(x is True for x in v)}/{sum(x == 'UNKNOWN' for x in v)}/{sum(x is False for x in v)}"
    return (count([it for it in fixture if it['labels']['sensitive'].startswith('yes')]),
            count([it for it in fixture if it['labels']['sensitive'] == 'no']))


def summary(fixture, ans):
    """One row per model: flows strict and +alt for both styles, security from either style, sensitive split."""
    label = {it['fingerprint']: it['labels']['flow'].split(' ')[0] for it in fixture}
    sec = [fp for fp, l in label.items() if l == 'security']
    pc = lambda f: '/'.join(f'{f(m):.0%}' for m in MODES)
    print(f"{'model':18}{'flows p/c':>11}{'+alt* p/c':>11}{'noise p/c':>11}{'security':>10}{'false al.':>10}"
          f"{'sens yes-rows y/?/n':>21}{'clean-rows y/?/n':>18}{'stable p/c':>12}")
    for k, a in ans.items():
        R = {m: (score(fixture, a, m), score(fixture, a, m, accept_alt=True)) for m in MODES}
        final = defaultdict(set)
        for m in MODES:
            dis = {d[0]: d[2] for d in R[m][0]['disagreements']}
            for fp in label:
                final[fp].add(dis.get(fp, label[fp]))
        sy, sn = sens_split(R['predicate'][0], fixture)   # sensitive doesn't depend on the flow style
        print(f"{k:18}{pc(lambda m: R[m][0]['measures']['flow_agreement_balanced']):>11}"
              f"{pc(lambda m: R[m][1]['measures']['flow_agreement_balanced']):>11}"
              f"{pc(lambda m: R[m][0]['rungs']['r1_noise_vs_signal_balanced']):>11}"
              f"{sum('security' in final[fp] for fp in sec):>7}/{len(sec)}"
              f"{sum(1 for fp in label if label[fp] != 'security' and 'security' in final[fp]):>10}"
              f"{sy:>21}{sn:>18}{pc(lambda m: R[m][0]['measures']['stability']):>12}")
    rep = next(iter(R.values()))[0]['repeated_draw_rows'] if ans else {}
    print(f"\n* +alt counts Claude's draft alternatives, not yet approved. Rows sent fewer than 3 distinct "
          f"example pairs (stability is weaker evidence there): {rep}")


def main():
    fixture = json.load(open(sys.argv[1]))
    rows = '--rows' in sys.argv
    runs = dict(a.split('=', 1) for a in sys.argv[2:] if a != '--rows')
    ans = {k: load(v) for k, v in runs.items()}
    if rows:
        return summary(fixture, ans)
    R = {(k, m): (score(fixture, ans[k], m), score(fixture, ans[k], m, accept_alt=True)) for k in runs for m in MODES}
    cols = [(k, m) for k in runs for m in MODES]
    print(f"{'measure':26}" + ''.join(f"{(k + '/' + m[:4])[:14]:>15}" for k, m in cols))
    rows = [
        ('noise vs signal', lambda r, a: r['rungs']['r1_noise_vs_signal_balanced']),
        ('security recall', lambda r, a: r['rungs']['r2_security_recall']),
        ('security false alarms', lambda r, a: r['rungs']['r2_security_false_alarms']),
        ('flows per flow', lambda r, a: r['measures']['flow_agreement_balanced']),
        ('flows +alt (unapproved)', lambda r, a: a['measures']['flow_agreement_balanced']),
        ('sensitive recall', lambda r, a: r['measures']['sensitive_recall']),
        ('stability', lambda r, a: r['measures']['stability']),
        ('group consistency', lambda r, a: r['measures']['group_consistency']),
        ('unknown rate', lambda r, a: r['unknown_rate']),
    ] + [(f'flows {src}', (lambda s: lambda r, a: r['rungs'][f'r7_flow_balanced_{s}'])(src))
         for src in sorted({it['fingerprint'].split(':')[0] for it in fixture})]
    for name, f in rows:
        print(f'{name:26}' + ''.join(f'{f(*R[c]):>15}' for c in cols))

    label = {it['fingerprint']: it['labels']['flow'].split(' ')[0] for it in fixture}
    sec = [fp for fp, l in label.items() if l == 'security']
    print()
    for k in runs:
        final = defaultdict(set)
        for m in MODES:
            dis = {d[0]: d[2] for d in R[(k, m)][0]['disagreements']}
            for fp in label:
                final[fp].add(dis.get(fp, label[fp]))
        fa = [fp for fp in label if label[fp] != 'security' and 'security' in final[fp]]
        print(f"{k}: security if either style says so {sum('security' in final[fp] for fp in sec)}/{len(sec)}, "
              f"false alarms {fa}")
    print()
    for k in runs:
        sy, sn = sens_split(R[(k, 'predicate')][0], fixture)
        g = defaultdict(list)
        for r in ans[k]:
            for f, p in r['flow_predicates'].items():
                g[(r['fingerprint'], r['draw'], f)].append(p)
        spread = [max(v) - min(v) for v in g.values()]
        print(f'{k}: sensitive on labelled-yes (yes/unsure/no) {sy}, on labelled-no {sn}; '
              f'identical-call spread median {st.median(spread):.3f} max {max(spread):.3f}')
    shared = set.intersection(*({d[0] for d in R[c][1]['disagreements']} for c in cols))
    strict = set.intersection(*({d[0] for d in R[c][0]['disagreements']} for c in cols))
    print(f'\nwrong in every run, strict: {sorted(strict)}')
    print(f'wrong in every run, unapproved alternatives accepted: {sorted(shared)}')
    assert set(FLOW_ORDER) >= set(label.values())


if __name__ == '__main__':
    main()
