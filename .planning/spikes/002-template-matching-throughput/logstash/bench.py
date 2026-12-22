#!/usr/bin/env python3
"""
H2 benchmark inside Logstash: passthrough vs matcher pipeline, same data, same container image and limits.

    python3 bench.py DATA_DIR OUT.json [--reps 3] [--workers 1 8]

Each run starts a fresh Logstash 9.5.2 container (podman), reads DATA_DIR/bench.ndjson in read mode, and polls
_node/stats every second. Rate = events.out per second between 10% and 90% of the file (steady state, excludes
JVM warm-up and the tail). Per-plugin durations come from the same stats API at the end of the run.
Runs alternate baseline/matcher so drift in the host affects both arms alike.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import time
import urllib.request

IMAGE = 'docker.elastic.co/logstash/logstash:9.5.2'
CONF = os.path.dirname(os.path.abspath(__file__))
PORT = 19600


def stats():
    with urllib.request.urlopen(f'http://127.0.0.1:{PORT}/_node/stats/pipelines/main', timeout=5) as r:
        return json.load(r)['pipelines']['main']


def run_once(data, conf, workers, total, timeout=900):
    name = 'h2bench'
    subprocess.run(['podman', 'rm', '-f', name], capture_output=True)
    subprocess.run(['podman', 'run', '-d', '--name', name, '--cpus', '8', '-p', f'{PORT}:9600',
                    '-e', 'LS_JAVA_OPTS=-Xms2g -Xmx2g', '-e', 'XPACK_MONITORING_ENABLED=false',
                    '-v', f'{data}:/data:ro', '-v', f'{CONF}:/conf:ro', IMAGE,
                    '-f', f'/conf/{conf}', '--pipeline.workers', str(workers), '--pipeline.batch.size', '125'],
                   check=True, capture_output=True)
    samples = []
    t0 = time.time()
    try:
        while time.time() - t0 < timeout:
            time.sleep(1)
            try:
                s = stats()
            except Exception:
                continue
            out = (s.get('events') or {}).get('out')
            if out is None:  # pipeline still starting
                continue
            samples.append((time.time(), out))
            if out >= total:
                break
        try:
            final = stats()
        except Exception:
            final = None
    finally:
        logs = subprocess.run(['podman', 'logs', name], capture_output=True, text=True).stdout
        subprocess.run(['podman', 'rm', '-f', name], capture_output=True)
    lo, hi = 0.1 * total, 0.9 * total
    reached = samples[-1][1] if samples else 0
    if reached < hi:  # timed out, or the pipeline never started: a FAILED run, never a slow one
        return {'status': 'FAILED', 'reason': f'events.out reached {reached} of {total} within {timeout}s',
                'eps': None, 'events_out': reached, 'filters': {}, 'worker_utilization': None,
                'seconds': round(time.time() - t0, 1), 'log_tail': logs[-2000:]}
    a = next(x for x in samples if x[1] >= lo)
    b = next(x for x in samples if x[1] >= hi)
    rate = (b[1] - a[1]) / (b[0] - a[0])
    filters = {}
    for f in final['plugins'].get('filters', []):
        ev = f.get('events', {})
        n = ev.get('in') or 0
        filters[f.get('id')] = {'events_in': n, 'duration_ms': ev.get('duration_in_millis'),
                                'us_per_event': round(1000 * ev.get('duration_in_millis', 0) / n, 3) if n else None}
    flow = final.get('flow', {})
    return {'status': 'OK', 'eps': round(rate, 1), 'events_out': final['events']['out'], 'filters': filters,
            'worker_utilization': flow.get('worker_utilization', {}).get('lifetime'),
            'seconds': round(samples[-1][0] - t0, 1)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('data')
    ap.add_argument('out')
    ap.add_argument('--reps', type=int, default=3)
    ap.add_argument('--workers', type=int, nargs='+', default=[1, 8])
    a = ap.parse_args()
    with open(os.path.join(a.data, 'bench.ndjson')) as f:
        total = sum(1 for _ in f)
    runs = []
    for w in a.workers:
        for rep in range(a.reps):
            for conf in ('baseline.conf', 'matcher.conf'):
                r = run_once(a.data, conf, w, total)
                r.update(conf=conf, workers=w, rep=rep)
                runs.append(r)
                print(json.dumps({k: r.get(k) for k in ('conf', 'workers', 'rep', 'status', 'eps', 'worker_utilization', 'seconds', 'reason')}), flush=True)
    summary = {}
    for w in a.workers:
        base = [r['eps'] for r in runs if r['workers'] == w and r['conf'] == 'baseline.conf' and r['status'] == 'OK']
        mat = [r['eps'] for r in runs if r['workers'] == w and r['conf'] == 'matcher.conf' and r['status'] == 'OK']
        failed = sum(1 for r in runs if r['workers'] == w and r['status'] != 'OK')
        if not base or not mat:  # no comparison possible: say so, don't print a number
            summary[w] = {'status': 'FAILED', 'failed_runs': failed}
            continue
        mb, mm = statistics.median(base), statistics.median(mat)
        summary[w] = {'status': 'OK' if not failed else 'PARTIAL', 'failed_runs': failed,
                      'baseline_eps_median': mb, 'matcher_eps_median': mm,
                      'loss_pct': round(100 * (mb - mm) / mb, 2),
                      'baseline_eps_all': base, 'matcher_eps_all': mat}
    with open(a.out, 'w') as f:
        json.dump({'total_events': total, 'image': IMAGE, 'runs': runs, 'summary': summary}, f, indent=1)
    print(json.dumps(summary, indent=1))


if __name__ == '__main__':
    main()
