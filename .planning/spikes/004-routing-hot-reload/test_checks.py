#!/usr/bin/env python3
"""Offline proof that the consistency checker's new assertions can fail, each at its own check.
    python3 test_checks.py BASE_DIR
Builds tiny check.tsv files by hand (no Logstash): a correct one, then one mutation per assertion."""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import release as R  # noqa: E402
import run_h4 as H  # noqa: E402

base = sys.argv[1]
ref = H.load_ref(base)
N = 200
RUN = {'swaps': [{'seq': 2, 't_ms': 10_000}]}  # release 1 until t=10 s, then release 2


def line(n, seq, t):
    fp, row = R.expected(ref[n % H.REF_N], seq, True)
    return f'{n}\t{fp or ""}\t{seq}\t{row["flow"]}\t{t}\n'


def good():
    return [line(n, 1, 5_000) for n in range(N // 2)] + [line(n, 2, 12_000) for n in range(N // 2, N)]


def score(lines):
    d = tempfile.mkdtemp()
    with open(os.path.join(d, 'check.tsv'), 'w') as f:
        f.writelines(lines)
    r = H.check_consistency(base, d, RUN, True, N)
    return {k: r[k]['verdict'] for k in ('consistency', 'staleness', 'monotonic', 'complete')}, r


cases = {
    'clean': (good(), {'consistency': 'PASS', 'staleness': 'PASS', 'monotonic': 'PASS', 'complete': 'PASS'}),
    # release 1 still applied 1.5 s after release 2 went out: over the 1 s target (+0.2 s clock)
    'stale_1500ms': (good()[:-1] + [line(N - 1, 1, 11_500)], {'consistency': 'PASS', 'staleness': 'FAIL', 'monotonic': 'PASS', 'complete': 'PASS'}),
    # 0.9 s late is inside the target: must stay green, and be counted as a late event
    'late_900ms_ok': (good()[:-1] + [line(N - 1, 1, 10_900)], {'consistency': 'PASS', 'staleness': 'PASS', 'monotonic': 'PASS', 'complete': 'PASS'}),
    # node used release 2 from t=10.1 s, then release 1 again at 11.1 s: inside staleness's window, not monotonic
    'regressed': ([line(n, 1, 5_000) for n in range(N // 2)] + [line(n, 2, 10_100) for n in range(N // 2, N - 1)]
                  + [line(N - 1, 1, 11_100)], {'consistency': 'PASS', 'staleness': 'PASS', 'monotonic': 'FAIL', 'complete': 'PASS'}),
    'lost_event': (good()[:-1], {'consistency': 'PASS', 'staleness': 'PASS', 'monotonic': 'PASS', 'complete': 'FAIL'}),
    'duplicate': (good()[:-1] + [good()[0]], {'consistency': 'PASS', 'staleness': 'PASS', 'monotonic': 'PASS', 'complete': 'FAIL'}),
}
bad = 0
for name, (lines, want) in cases.items():
    got, r = score(lines)
    ok = got == want
    bad += not ok
    print(json.dumps({'case': name, 'ok': ok, 'got': got, 'late_events': r['late_events'], 'stale_ms_max': r['stale_ms_max']}))
sys.exit(1 if bad else 0)
