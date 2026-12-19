#!/usr/bin/env python3
"""Compare several models' H3 answers side by side (exploratory; the H3 verdict is score.py's).

  python compare.py <fixture.json> name=answers.jsonl [name=answers.jsonl ...] [--rows]

--rows prints one row per model (flows from its better question style) instead of the side-by-side table.

Prints, per model and question style: the rung measures, then security when EITHER style says security, the
sensitive-data answers split by label (yes / unsure / no), how much identical calls vary, and the misses every run
shares (alternatives accepted)."""
import json, statistics as st, sys
from collections import defaultdict
from score import score, FLOW_ORDER

MODES = ('predicate', 'choice')


def load(path):
    return [json.loads(l) for l in open(path) if l.strip()]


def summary(fixture, ans):
    """One row per model: the better question style for flows, security from either style, sensitive split."""
    label = {it['fingerprint']: it['labels']['flow'].split(' ')[0] for it in fixture}
    sec = [fp for fp, l in label.items() if l == 'security']
    yes = [it for it in fixture if it['labels']['sensitive'].startswith('yes')]
    no = [it for it in fixture if it['labels']['sensitive'] == 'no']
    print(f"{'model':16}{'flows+alt':>11}{'noise/sig':>11}{'security':>10}{'false al.':>11}"
          f"{'sens yes-rows y/?/n':>21}{'clean-rows y/?/n':>18}{'stable':>8}")
    for k, a in ans.items():
        R = {m: (score(fixture, a, m), score(fixture, a, m, accept_alt=True)) for m in MODES}
        best = max(MODES, key=lambda m: R[m][1]['measures']['flow_agreement_balanced'])
        final = defaultdict(set)
        for m in MODES:
            dis = {d[0]: d[2] for d in R[m][0]['disagreements']}
            for fp in label:
                final[fp].add(dis.get(fp, label[fp]))
        by = defaultdict(list)
        for r in a:
            by[r['fingerprint']].append(r['sensitive'])
        def split(rows):
            med = [st.median(by[it['fingerprint']]) for it in rows]
            return f"{sum(x >= 0.8 for x in med)}/{sum(0.2 < x < 0.8 for x in med)}/{sum(x <= 0.2 for x in med)}"
        r, ra = R[best]
        print(f"{k:16}{ra['measures']['flow_agreement_balanced']:>8.0%} {best[0]}"
              f"{r['rungs']['r1_noise_vs_signal_balanced']:>11.0%}"
              f"{sum('security' in final[fp] for fp in sec):>7}/{len(sec)}"
              f"{sum(1 for fp in label if label[fp] != 'security' and 'security' in final[fp]):>11}"
              f"{split(yes):>21}{split(no):>18}{r['measures']['stability']:>8.0%}")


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
        ('flows, alternatives ok', lambda r, a: a['measures']['flow_agreement_balanced']),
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
        by = defaultdict(list)
        for r in ans[k]:
            by[r['fingerprint']].append(r['sensitive'])
        def split(rows):
            med = [st.median(by[it['fingerprint']]) for it in rows]
            return (sum(x >= 0.8 for x in med), sum(0.2 < x < 0.8 for x in med), sum(x <= 0.2 for x in med))
        yes = [it for it in fixture if it['labels']['sensitive'].startswith('yes')]
        no = [it for it in fixture if it['labels']['sensitive'] == 'no']
        g = defaultdict(list)
        for r in ans[k]:
            for f, p in r['flow_predicates'].items():
                g[(r['fingerprint'], r['draw'], f)].append(p)
        spread = [max(v) - min(v) for v in g.values()]
        print(f'{k}: sensitive on labelled-yes (yes/unsure/no) {split(yes)}, on labelled-no {split(no)}; '
              f'identical-call spread median {st.median(spread):.3f} max {max(spread):.3f}')
    shared = set.intersection(*({d[0] for d in R[c][1]['disagreements']} for c in cols))
    print(f'\nwrong in every run (alternatives accepted): {sorted(shared)}')
    assert set(FLOW_ORDER) >= set(label.values())


if __name__ == '__main__':
    main()
