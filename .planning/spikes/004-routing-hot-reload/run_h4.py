#!/usr/bin/env python3
"""
Spike 004 (H4): routing inside Logstash with flows as data (D-17), and hot reload of the release (D-07).

    python3 run_h4.py prep DATA_DIR BASE_DIR                 # derived inputs, once (DATA_DIR outside the repo)
    python3 run_h4.py correctness DATA_DIR BASE_DIR OUT.json --arm snapshot|translate [--mutant M] [--oracle-mutant]
    python3 run_h4.py consistency DATA_DIR BASE_DIR OUT.json --arm A --rows N [--mutant M]
    python3 run_h4.py stall DATA_DIR BASE_DIR OUT.json --arm A --rows N [--no-swaps] [--mutant M]

Arms (same Logstash 9.5.2 image, same tail, same probe around the lookup step):
  translate  spike 002's template_match.rb (templates load in register only) + translate (replace, refresh 1 s)
  snapshot   logstash/snapshot_route.rb: one AtomicReference snapshot of the whole release, swapped by a loader thread
Modes:
  correctness  204k reference events (spike 002's held-out set, real + synthetic), 1 worker, pipeline.ordered,
               release 1, file outputs standing in for ES index / archive prefix. Every event checked against the
               oracle (release.py), one named check per action so a mutant fails at its own check.
  consistency  the reference set 5x (1.02M), 8 workers, release swapped every 1 s, no tail. Every event's
               fingerprint and flow row must match the release it was stamped with (no skew), and that release must
               be the one live at the time (no stale or unrevoked rows).
  stall        2 x spike 002's 2M bench events, 8 workers, null outputs behind the full tail, release swapped every
               3 s (or not at all). Reports the lookup step's latency per second around swaps vs steady state, and
               the time from swap to the first event stamped with the new release.
A run that does not finish is FAILED, never a number. A check with nothing to check is UNKNOWN, never PASS.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
M002 = os.path.join(HERE, '..', '002-template-matching-throughput', 'logstash')
sys.path.insert(0, HERE)
import release as R  # noqa: E402

IMAGE = 'docker.elastic.co/logstash/logstash:9.5.2'
PORT = 19601
NAME = 'h4run'
REF_N = 204_000  # lines in spike 002's ref.ndjson / reference.json

# name -> (file, exact text, replacement). Each must turn its own check red.
MUTANTS = {
    'translate_merge': ('pipeline.conf', 'refresh_behaviour => "replace"', 'refresh_behaviour => "merge"'),
    'no_shadow_guard': ('pipeline.conf', 'if [@metadata][d][shadow] {', 'if [@metadata][d][no_such_field] {'),
    'inplace_swap': ('snapshot_route.rb', "        @ref.set(build(target)) if target != @ref.get[:target]\n",
                     "        inplace_swap(target) if target != @ref.get[:target]\n"),
    'sleep_on_worker': ('snapshot_route.rb', "  s = @ref.get   # one read per event: template and decision come from the same release\n",
                        "  s = @ref.get   # one read per event: template and decision come from the same release\n"
                        "  if s[:seq] != @seen_seq then @seen_seq = s[:seq]; sleep 0.5 end\n"),
}
# inplace_swap also needs a live, mutable snapshot: thaw it at register and refill its tables on a swap
INPLACE_EXTRA = ('snapshot_route.rb',
                 "  @ref = AtomicReference.new(build(File.readlink(@link)))",
                 "  @ref = AtomicReference.new(thaw(build(File.readlink(@link))))", '''
def thaw(s)
  { target: s[:target], seq: s[:seq], tpl: s[:tpl].dup, tree: s[:tree].dup, ws: s[:ws], masks: s[:masks],
    dec: s[:dec].dup, holding: s[:holding] }
end

def inplace_swap(target)   # MUTANT: clear and refill the live tables; readers can see a half-built release
  nxt = build(target)
  s = @ref.get
  s[:target] = target
  s[:seq] = nxt[:seq]
  s[:holding] = nxt[:holding]
  s[:dec].clear
  s[:tpl].clear
  s[:tree].clear
  nxt[:tree].each { |k, v| s[:tree][k] = v }
  nxt[:tpl].each { |k, v| s[:tpl][k] = v }
  nxt[:dec].each { |k, v| s[:dec][k] = v }
end
''')

INPUT = ('input {{ file {{ path => "/data/{f}" mode => "read" sincedb_path => "/dev/null" codec => json '
         'file_completed_action => "log" file_completed_log_path => "/tmp/done.log" }} }}')
LOOKUP = {
    'translate': '''  ruby { id => "match" path => "/m002/template_match.rb" script_params => { "templates" => "/base/templates.json" "tree" => "/base/tree.json" "masks" => "/base/masks.json" } }
  translate { id => "lookup" source => "[@metadata][fp]" target => "[@metadata][d]" dictionary_path => "/rel/current/decisions.json" refresh_behaviour => "replace" refresh_interval => 1 }
  ruby { id => "fallback" path => "/conf/fallback.rb" }''',
    'snapshot': '''  ruby { id => "lookup" path => "/conf/snapshot_route.rb" script_params => { "release_dir" => "/rel" "poll_ms" => "500" } }''',
}
TAIL = '''  if [@metadata][d][shadow] {
    mutate { id => "shadow_record" add_tag => ["would_apply"] }
  } else {
    if [@metadata][d][drop] { drop { id => "action_drop" } }
    ruby { id => "actions" path => "/conf/actions.rb" }
  }'''
OUTPUTS = {
    'correctness': '''  if [@metadata][d][es_index] != "" { file { id => "sink_es" path => "/out/es/%{[@metadata][d][es_index]}.ndjson" codec => json_lines } }
  if [@metadata][d][archive_prefix] != "" { file { id => "sink_archive" path => "/out/archive/%{[@metadata][d][archive_prefix]}.ndjson" codec => json_lines } }''',
    'consistency': '''  file { id => "sink_check" path => "/out/check.tsv" codec => line { format => "%{n}	%{_fp}	%{_seq}	%{_flow}	%{_t}" } }''',
    'stall': '''  if [@metadata][d][es_index] != "" { null { id => "sink_es" } }
  if [@metadata][d][archive_prefix] != "" { null { id => "sink_archive" } }''',
}
DATA_FILE = {'correctness': 'ref_n.ndjson', 'consistency': 'ref5_n.ndjson', 'stall': 'bench4m.ndjson'}


def pipeline_conf(arm: str, mode: str) -> str:
    stamp = 'true' if mode == 'consistency' else 'false'
    filters = ['  ruby { id => "probe_start" path => "/conf/probe_start.rb" }', LOOKUP[arm],
               f'  ruby {{ id => "probe_end" path => "/conf/probe_end.rb" script_params => {{ "out" => "/out/probe.ndjson" "stamp_time" => "{stamp}" }} }}']
    if mode != 'consistency':
        filters.append(TAIL)
    if mode in ('correctness', 'consistency'):
        filters.append('  ruby { id => "stamp" path => "/conf/stamp.rb" }')
    return (INPUT.format(f=DATA_FILE[mode]) + '\nfilter {\n' + '\n'.join(filters) + '\n}\noutput {\n'
            + OUTPUTS[mode] + '\n}\n')


def conf_dir(arm: str, mode: str, mutant: str | None) -> str:
    d = tempfile.mkdtemp(prefix='h4conf_')
    for f in os.listdir(os.path.join(HERE, 'logstash')):
        shutil.copy(os.path.join(HERE, 'logstash', f), d)
    with open(os.path.join(d, 'pipeline.conf'), 'w') as f:
        f.write(pipeline_conf(arm, mode))
    edits = []
    if mutant:
        edits.append(MUTANTS[mutant][:3])
        if mutant == 'inplace_swap':
            edits.append(INPLACE_EXTRA[:3])
    for fname, old, new in edits:
        p = os.path.join(d, fname)
        text = open(p).read()
        if text.count(old) != 1:
            raise SystemExit(f'mutant {mutant}: expected exactly one "{old[:60]}" in {fname}')
        text = text.replace(old, new)
        if mutant == 'inplace_swap' and fname == 'snapshot_route.rb' and 'def thaw' not in text:
            text += INPLACE_EXTRA[3]
        open(p, 'w').write(text)
    os.chmod(d, 0o755)
    return d


def stats():
    with urllib.request.urlopen(f'http://127.0.0.1:{PORT}/_node/stats/pipelines/main', timeout=5) as r:
        return json.load(r)['pipelines']['main']


def swap_in_container(seq: int) -> int:
    """Atomic symlink swap inside the container; returns the container clock (ms) right after the swap."""
    r = subprocess.run(['podman', 'exec', NAME, 'sh', '-c',
                        f'ln -sfn release_{seq} /rel/current.tmp && mv -T /rel/current.tmp /rel/current && date +%s%3N'],
                       capture_output=True, text=True, check=True)
    return int(r.stdout.strip())


def run_logstash(data, base, rel, out, conf, workers, ordered, total, swap_every=None, last_seq=1, swap_start=3,
                 timeout=900):
    subprocess.run(['podman', 'rm', '-f', NAME], capture_output=True)
    cmd = ['podman', 'run', '-d', '--name', NAME, '--cpus', '8', '-p', f'{PORT}:9600',
           '-e', 'LS_JAVA_OPTS=-Xms2g -Xmx2g', '-e', 'XPACK_MONITORING_ENABLED=false',
           '-v', f'{data}:/data:ro', '-v', f'{base}:/base:ro', '-v', f'{os.path.abspath(M002)}:/m002:ro',
           '-v', f'{conf}:/conf:ro', '-v', f'{rel}:/rel', '-v', f'{out}:/out', IMAGE,
           '-f', '/conf/pipeline.conf', '--pipeline.workers', str(workers), '--pipeline.batch.size', '125']
    if ordered:
        cmd += ['--pipeline.ordered', 'true']
    subprocess.run(cmd, check=True, capture_output=True)
    swaps, samples = [], []
    t0 = time.time()
    next_swap, seq, started, status, reason = None, 1, None, 'FAILED', 'timeout'
    try:
        stable = 0
        last_out = -1
        while time.time() - t0 < timeout:
            time.sleep(0.5)
            try:
                s = stats()
            except Exception:
                if subprocess.run(['podman', 'inspect', '-f', '{{.State.Running}}', NAME], capture_output=True,
                                  text=True).stdout.strip() != 'true':
                    reason = 'container exited'
                    break
                continue
            ev = s.get('events') or {}
            n_in, n_out = ev.get('in') or 0, ev.get('out') or 0
            if n_in and started is None:
                started = time.time()
                if swap_every:
                    next_swap = started + swap_start
            samples.append((time.time(), n_in, n_out))
            if next_swap and time.time() >= next_swap and seq < last_seq and n_in < total:
                seq += 1
                swaps.append({'seq': seq, 't_ms': swap_in_container(seq)})
                next_swap += swap_every
            if n_in >= total:
                stable = stable + 1 if n_out == last_out else 0
                if stable >= 6:
                    status, reason = 'OK', None
                    break
            last_out = n_out
        final = None
        try:
            final = stats()
        except Exception:
            pass
    finally:
        logs = subprocess.run(['podman', 'logs', NAME], capture_output=True, text=True)
        subprocess.run(['podman', 'rm', '-f', NAME], capture_output=True)
    log_text = logs.stdout + logs.stderr
    filters = {}
    for f in ((final or {}).get('plugins') or {}).get('filters', []):
        e = f.get('events', {})
        n = e.get('in') or 0
        filters[f.get('id')] = {'events_in': n, 'us_per_event': round(1000 * e.get('duration_in_millis', 0) / n, 3) if n else None}
    eps = None
    if status == 'OK':
        lo, hi = 0.1 * total, 0.9 * total
        a = next((x for x in samples if x[1] >= lo), None)
        b = next((x for x in samples if x[1] >= hi), None)
        if a and b and b[0] > a[0]:
            eps = round((b[1] - a[1]) / (b[0] - a[0]), 1)
    return {'status': status, 'reason': reason, 'eps_in': eps, 'events': (final or {}).get('events'),
            'filters': filters, 'swaps': swaps, 'seconds': round(time.time() - t0, 1),
            'snapshot_log': [l for l in log_text.splitlines() if 'h4 snapshot' in l][:20],
            'errors': [l[:300] for l in log_text.splitlines() if 'ERROR' in l or 'Exception' in l][:10]}


def fresh_dirs(base, arm, rows, n_releases):
    rel = tempfile.mkdtemp(prefix='h4rel_', dir=os.environ.get('H4_TMP'))
    out = tempfile.mkdtemp(prefix='h4out_', dir=os.environ.get('H4_TMP'))
    for d in (rel, out):
        os.chmod(d, 0o777)
    renumber = arm == 'snapshot'
    for s in range(1, n_releases + 1):
        R.write_release(base, rel, s, rows, renumber)
    R.point_current(rel, 1)
    return rel, out, renumber


def load_ref(base):
    with open(os.path.join(base, 'reference.json')) as f:
        return json.load(f)


def verdict(c):
    if c['checked'] == 0:
        return 'UNKNOWN'
    return 'FAIL' if c['failed'] else 'PASS'


def new_check():
    return {'checked': 0, 'failed': 0, 'examples': []}


def fail(c, n, why):
    c['failed'] += 1
    if len(c['examples']) < 5:
        c['examples'].append({'n': n, 'why': why})


# ---------------------------------------------------------------- correctness
def check_correctness(data, base, out, arm, oracle_mutant=False):
    ref = load_ref(base)
    msgs = []
    with open(os.path.join(data, 'ref_n.ndjson')) as f:
        for line in f:
            msgs.append(json.loads(line)['message'])
    es, ar, dup = {}, {}, 0
    for sink, store in (('es', es), ('archive', ar)):
        d = os.path.join(out, sink)
        if not os.path.isdir(d):
            continue
        for fn in os.listdir(d):
            where = fn[:-len('.ndjson')]
            with open(os.path.join(d, fn)) as f:
                for line in f:
                    e = json.loads(line)
                    if e['n'] in store:
                        dup += 1
                    store[e['n']] = (where, e)
    checks = {k: new_check() for k in ('lookup', 'routing', 'drop', 'sample', 'redact', 'shadow')}
    checks['routing']['duplicates'] = dup
    if dup:
        checks['routing']['failed'] += dup
    per_flow = {}
    for n in range(REF_N):
        fp, row = R.expected(ref[n], 1, False)
        want_seq = -1 if (arm == 'translate' and row['flow'] == 'holding') else row['seq']  # fallback.rb has no seq
        if oracle_mutant and row['flow'] == 'ops':
            row = dict(row, es_index='logs-ops-WRONG')
        flow = row['flow']
        per_flow[flow] = per_flow.get(flow, 0) + 1
        got_es, got_ar = es.get(n), ar.get(n)
        for got in (got_es, got_ar):
            if got:
                c = checks['lookup']
                c['checked'] += 1
                e = got[1]
                if e.get('_fp', '') != (fp or '') or e.get('_flow') != flow or e.get('_seq') != want_seq:
                    fail(c, n, f"fp/flow/seq {e.get('_fp')}/{e.get('_flow')}/{e.get('_seq')} != {fp}/{flow}/{want_seq}")
        want_es = row['es_index'] or None
        want_ar = row['archive_prefix'] or None
        if flow == 'noise':
            c = checks['drop']
            c['checked'] += 1
            if got_es or got_ar:
                fail(c, n, 'dropped flow delivered')
        elif flow == 'debug':
            c = checks['sample']
            c['checked'] += 1
            keep = R.keep_after_sample(msgs[n], row['sample_permille'])
            if keep != bool(got_es) or got_ar or (got_es and got_es[0] != want_es):
                fail(c, n, f'keep={keep} got_es={got_es and got_es[0]}')
        elif flow == 'restricted':
            c = checks['redact']
            c['checked'] += 1
            e = got_es and got_es[1]
            if not got_es or got_es[0] != want_es or got_ar:
                fail(c, n, f'routed to {got_es and got_es[0]}')
            elif 'email' in ((e.get('attributes') or {}).get('user') or {}) or 'card' not in (e.get('attributes') or {}):
                fail(c, n, 'email kept or card removed')
        elif flow == 'shadow_drop':
            c = checks['shadow']
            c['checked'] += 1
            e = got_es and got_es[1]
            if not got_es or got_es[0] != want_es or got_ar:
                fail(c, n, f'shadow flow acted: delivered to {got_es and got_es[0]}')
            elif 'would_apply' not in (e.get('tags') or []) or 'email' not in e['attributes']['user']:
                fail(c, n, 'not recorded, or changed')
        else:  # ops, access (ES + archive), cold (archive only), holding
            c = checks['routing']
            c['checked'] += 1
            if (got_es and got_es[0]) != want_es or (got_ar and got_ar[0]) != want_ar:
                fail(c, n, f'es={got_es and got_es[0]} archive={got_ar and got_ar[0]} want {want_es}/{want_ar}')
            elif got_es and 'email' not in got_es[1]['attributes']['user']:
                fail(c, n, 'redacted outside the redact flow')
    extra = (set(es) | set(ar)) - set(range(REF_N))
    if extra:
        checks['routing']['failed'] += len(extra)
    return {'checks': {k: dict(v, verdict=verdict(v)) for k, v in checks.items()}, 'events_per_flow': per_flow}


# ---------------------------------------------------------------- consistency
def check_consistency(base, out, run, renumber, total, target_ms=1000, clock_ms=200, batch_ms=250):
    """consistency: the fingerprint and row an event got are exactly what its stamped release says (no skew).
    staleness: an event may use release s only from s's swap (minus clock_ms, the swap's own timing error) until
    target_ms + clock_ms after the release that replaced it (the H4 "live within 1 s" target). The lag of every
    late event is also reported, so a near-miss is visible, not just the verdict.
    monotonic: once the node has applied release k (first event stamped k), no event more than batch_ms later
    uses an older release. Independent of swap timing: it catches a node that keeps an old row it should have
    replaced or removed (translate's merge never removes a revoked key).
    complete: every event n in 0..total-1 appears exactly once."""
    ref = load_ref(base)
    swap_at = {1: -10**18}
    for sw in run['swaps']:
        swap_at[sw['seq']] = sw['t_ms']
    last = max(swap_at)
    allow = target_ms + clock_ms

    def live(t):  # releases an event at time t may legitimately use
        ok = set()
        for s_, at in swap_at.items():
            end = swap_at[s_ + 1] + allow if s_ < last else 10**18
            if at - clock_ms <= t <= end:
                ok.add(s_)
        return ok

    checks = {'consistency': new_check(), 'staleness': new_check(), 'monotonic': new_check(), 'complete': new_check()}
    first_t = {}
    with open(os.path.join(out, 'check.tsv')) as f:
        for line in f:
            _, _, seq_s, _, t_s = line.rstrip('\n').split('\t')
            q, t = int(seq_s), int(t_s)
            if q != -1 and t < first_t.get(q, 10**18):
                first_t[q] = t
    applied = sorted(first_t.items(), key=lambda kv: kv[1])  # (seq, first time) in time order

    def newest_applied(t):
        best = 0
        for q, ft in applied:
            if ft + batch_ms > t:
                break
            best = max(best, q)
        return best

    stale_ms = []  # how long after being replaced each late event's release was still applied
    seen = bytearray(total)
    dup = 0
    with open(os.path.join(out, 'check.tsv')) as f:
        for line in f:
            n_s, fp, seq_s, flow, t_s = line.rstrip('\n').split('\t')
            n, seq, t = int(n_s), int(seq_s), int(t_s)
            if 0 <= n < total:
                dup += seen[n]
                seen[n] = 1
            base_id = ref[n % REF_N]
            ok = live(t)
            c = checks['staleness']
            c['checked'] += 1
            if seq == -1:  # translate holding: no seq; it must be a miss under some release live at t
                if not any(R.row_for(base_id, s_) is None for s_ in ok):
                    fail(c, n, f'holding at t={t}, but every live release {sorted(ok)} has a row')
                continue
            if seq < last and t > swap_at[seq + 1]:
                stale_ms.append(t - swap_at[seq + 1])
            if seq not in ok:
                fail(c, n, f'seq {seq} applied at t={t}, live releases {sorted(ok)}')
            c = checks['monotonic']
            c['checked'] += 1
            newest = newest_applied(t)
            if seq < newest:
                fail(c, n, f'seq {seq} at t={t}, after the node had applied seq {newest}')
            c = checks['consistency']
            c['checked'] += 1
            want_fp, want_row = R.expected(base_id, seq, renumber)
            if fp != (want_fp or '') or flow != want_row['flow']:
                fail(c, n, f'seq {seq}: fp/flow {fp}/{flow}, release says {want_fp}/{want_row["flow"]}')
    c = checks['complete']
    c['checked'] = total
    missing = total - sum(seen)
    if missing or dup:
        c['failed'] = missing + dup
        c['examples'] = [{'n': None, 'why': f'{missing} events missing, {dup} duplicated'}]
    res = {k: dict(v, verdict=verdict(v)) for k, v in checks.items()}
    stale_ms.sort()
    res['late_events'] = len(stale_ms)
    res['stale_ms_max'] = stale_ms[-1] if stale_ms else 0
    res['stale_ms_p99_of_late'] = stale_ms[int(0.99 * (len(stale_ms) - 1))] if stale_ms else 0
    res['swap_to_first_event_ms'] = first_seen_lags(out, run)
    res['swaps'] = len(run['swaps'])
    return res


def first_seen_lags(out, run):
    """Swap -> first event stamped with that release (probe_end's first_seen, same clock). A release never seen is
    'skipped' if a later one was seen (the node jumped over it) and 'no_traffic' if it was the last swap."""
    first = {}
    p = os.path.join(out, 'probe.ndjson')
    if os.path.exists(p):
        with open(p) as f:
            for line in f:
                for k, v in json.loads(line)['first_seen'].items():
                    first[int(k)] = min(v, first.get(int(k), v))
    lags = {}
    for sw in run['swaps']:
        if sw['seq'] in first:
            lags[sw['seq']] = first[sw['seq']] - sw['t_ms']
        else:
            lags[sw['seq']] = 'skipped' if any(k > sw['seq'] for k in first) else 'no_traffic'
    return lags


# ---------------------------------------------------------------- stall
def summarize_stall(out, run, settle_ms=3000):
    lines = []
    p = os.path.join(out, 'probe.ndjson')
    if os.path.exists(p):
        with open(p) as f:
            lines = [json.loads(l) for l in f]
    swap_t = [s['t_ms'] for s in run['swaps']]
    busy = [l for l in lines if l['n'] > 0]
    if not busy:
        return {'status': 'UNKNOWN', 'reason': 'no probe data'}
    t_first = busy[0]['t_ms']

    def near_swap(t):  # the probe line covers (t-1000, t]
        return any(s <= t <= s + settle_ms for s in swap_t)

    def pct(hists, q):
        tot = [sum(x) for x in zip(*hists)] if hists else []
        n = sum(tot)
        if not n:
            return None
        acc = 0
        for b, c in enumerate(tot):
            acc += c
            if acc >= q * n:
                return 2 ** b  # upper bound of the log2 bucket, in us
        return None

    steady = [l for l in busy if l['t_ms'] > t_first + 3000 and not near_swap(l['t_ms'])]
    around = [l for l in busy if near_swap(l['t_ms'])]
    per_swap = []
    for s in run['swaps']:
        w = [l for l in busy if s['t_ms'] <= l['t_ms'] <= s['t_ms'] + settle_ms]
        per_swap.append({'seq': s['seq'], 'max_us': max((l['max_us'] for l in w), default=None)})
    return {
        'steady': {'seconds': len(steady), 'max_us': max((l['max_us'] for l in steady), default=None),
                   'p99_us_le': pct([l['hist'] for l in steady], 0.99)},
        'around_swaps': {'seconds': len(around), 'max_us': max((l['max_us'] for l in around), default=None),
                         'p99_us_le': pct([l['hist'] for l in around], 0.99)},
        'per_swap': per_swap,
        'swap_to_first_event_ms': first_seen_lags(out, run),
    }


# ---------------------------------------------------------------- prep
def prep(data, base):
    os.makedirs(data, exist_ok=True)
    with open(os.path.join(base, 'ref.ndjson')) as f:
        msgs = [json.loads(l)['message'] for l in f]
    assert len(msgs) == REF_N, len(msgs)

    def ev(n, m):
        return json.dumps({'n': n, 'message': m, 'attributes': {'user': {'email': f'u{n}@example.test'}, 'card': 'c'}})
    with open(os.path.join(data, 'ref_n.ndjson'), 'w') as f:
        for i, m in enumerate(msgs):
            f.write(ev(i, m) + '\n')
    with open(os.path.join(data, 'ref5_n.ndjson'), 'w') as f:
        for r in range(5):
            for i, m in enumerate(msgs):
                f.write(ev(r * REF_N + i, m) + '\n')
    with open(os.path.join(data, 'bench4m.ndjson'), 'w') as f:
        for _ in range(2):
            with open(os.path.join(base, 'bench.ndjson')) as g:
                shutil.copyfileobj(g, f)


def count_lines(p):
    with open(p, 'rb') as f:
        return sum(1 for _ in f)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('mode', choices=['prep', 'correctness', 'consistency', 'stall'])
    ap.add_argument('data')
    ap.add_argument('base')
    ap.add_argument('out', nargs='?')
    ap.add_argument('--arm', choices=['snapshot', 'translate'])
    ap.add_argument('--rows', type=int, default=1000)
    ap.add_argument('--mutant', choices=sorted(MUTANTS))
    ap.add_argument('--oracle-mutant', action='store_true')
    ap.add_argument('--no-swaps', action='store_true')
    a = ap.parse_args()
    data, base = os.path.abspath(a.data), os.path.abspath(a.base)
    if a.mode == 'prep':
        prep(data, base)
        return
    if a.mode == 'correctness':
        rel, out, renumber = fresh_dirs(base, a.arm, a.rows, 1)
        conf = conf_dir(a.arm, 'correctness', a.mutant)
        run = run_logstash(data, base, rel, out, conf, 1, True, REF_N)
        result = check_correctness(data, base, out, a.arm, a.oracle_mutant) if run['status'] == 'OK' else None
    elif a.mode == 'consistency':
        rel, out, renumber = fresh_dirs(base, a.arm, a.rows, 40)
        conf = conf_dir(a.arm, 'consistency', a.mutant)
        run = run_logstash(data, base, rel, out, conf, 8, False, 5 * REF_N, swap_every=1, last_seq=40,
                           swap_start=1)
        result = check_consistency(base, out, run, renumber, 5 * REF_N) if run['status'] == 'OK' else None
    else:
        n_rel = 1 if a.no_swaps else 40
        rel, out, renumber = fresh_dirs(base, a.arm, a.rows, n_rel)
        conf = conf_dir(a.arm, 'stall', a.mutant)
        total = count_lines(os.path.join(data, 'bench4m.ndjson'))
        run = run_logstash(data, base, rel, out, conf, 8, False, total,
                           swap_every=None if a.no_swaps else 3, last_seq=n_rel)
        result = summarize_stall(out, run) if run['status'] == 'OK' else None
    doc = {'mode': a.mode, 'arm': a.arm, 'rows': a.rows, 'mutant': a.mutant, 'oracle_mutant': a.oracle_mutant,
           'no_swaps': a.no_swaps, 'image': IMAGE, 'run': run, 'result': result}
    with open(a.out, 'w') as f:
        json.dump(doc, f, indent=1)
    brief = {k: (v.get('verdict') if isinstance(v, dict) and 'verdict' in v else v)
             for k, v in ((result or {}).get('checks') or result or {}).items()}
    print(json.dumps({'mode': a.mode, 'arm': a.arm, 'rows': a.rows, 'mutant': a.mutant, 'status': run['status'],
                      'reason': run['reason'], 'eps_in': run['eps_in'], 'result': brief}, default=str)[:3000])
    shutil.rmtree(rel, ignore_errors=True)
    shutil.rmtree(out, ignore_errors=True)
    shutil.rmtree(conf, ignore_errors=True)


if __name__ == '__main__':
    main()
