#!/usr/bin/env python3
"""
Spike 001b: H1 on REAL logs replayed in time order (no resampling).

Why this exists: simulate.py draws events with replacement from a fixed pool of 8k Loghub lines,
so the set of templates it can ever see is bounded by construction and a plateau is guaranteed.
This harness replays real log files in their own order and models the design as written (§4.1, §4.3):

  - a CENTRAL miner learns only from misses (the holding destination);
  - nodes match against a FROZEN snapshot of the miner, released every --release-hours;
  - a hit = the frozen snapshot matches the event; a new fingerprint = the central miner creates a cluster.

Fingerprint = source (file:process) + template id (field set is constant for these files).
Outputs aggregate counts only: no templates or log text are written, since the inputs can be private.

    uv run python replay_real_order.py --release-hours 24 /var/log/install.log /var/log/jamf.log
    uv run python replay_real_order.py --no-mask ...      # mutation: must fail H1
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from drain3 import TemplateMiner
from drain3.template_miner_config import TemplateMinerConfig

# The masking rules ship with each release and the node matcher (ruby, Joni regex) applies the same strings, so
# every rule is written to mean the same thing in Python re and Ruby: ASCII classes only, and explicit lookarounds
# instead of \b (whose notion of a word character differs between the two on non-ASCII text).
_B = r'(?<![A-Za-z0-9_])'   # start of a word
_E = r'(?![A-Za-z0-9_])'    # end of a word
MASKING_RULES = [  # same intent as simulate.py's rules, minus its prefix strips (the parser removes prefixes)
    (_B + r'(?:[0-9]{1,3}\.){3}[0-9]{1,3}' + _E, '<IP>'),
    (_B + r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}' + _E, '<UUID>'),
    (_B + r'0x[0-9a-fA-F]+' + _E + '|' + _B + r'[0-9a-fA-F]{8,64}' + _E, '<HEX>'),
    (r'\[[0-9]+\]', '[<PID>]'),
    (_B + r'[0-9]+' + _E, '<NUM>'),
    (r'/(?:[a-zA-Z0-9_\-\.]+/)+[a-zA-Z0-9_\-\.]+', '<PATH>'),
]
MASKING = [(re.compile(p), r) for p, r in MASKING_RULES]
# Every character Python's str.split() treats as whitespace (which is what drain3 tokenises on). Runs of them are
# folded to one ASCII space before mining and before node-side matching, so both sides tokenise identically.
WHITESPACE_CLASS = r'[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+'
_WS = re.compile(WHITESPACE_CLASS)

# install.log: "2026-10-27 05:24:36-04 host proc[pid]: msg"
RX_ISO = re.compile(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})([+-]\d{2}) \S+ ([^\s\[:]+)(?:\[\d+\])?: ?(.*)$')
# jamf.log: "Sun Nov 09 14:57:49 Host Name With Spaces jamf[3251]: msg"
RX_BSD = re.compile(r'^\w{3} (\w{3} \d{2} \d{2}:\d{2}:\d{2}) .*? ([^\s\[:]+)\[\d+\]: ?(.*)$')


def infer_start_year(path: str, end_year: int) -> int:
    """BSD timestamps carry a weekday but no year: pick the latest year <= end_year whose calendar
    puts the first line's date on its stated weekday."""
    with open(path, encoding='utf-8', errors='replace') as f:
        for line in f:
            m = re.match(r'^(\w{3}) (\w{3} \d{2})', line)
            if m:
                for y in range(end_year, end_year - 8, -1):
                    try:
                        if datetime.strptime(f'{y} {m.group(2)}', '%Y %b %d').strftime('%a') == m.group(1):
                            return y
                    except ValueError:
                        continue
                break
    return end_year


def parse(path: str, year: int):
    """Yield (datetime, source, message) in file order. Lines without a header are joined to the
    previous event, as a Logstash multiline codec would. BSD-style years start at the weekday-inferred
    year and roll forward when the month goes backwards."""
    base = path.rsplit('/', 1)[-1]
    cur = None
    last_ts = None
    year = infer_start_year(path, year)
    last_month = None
    with open(path, encoding='utf-8', errors='replace') as f:
        for raw in f:
            line = raw.rstrip('\n')
            m = RX_ISO.match(line)
            if m:
                # convert to UTC with the line's own offset, so a DST change neither repeats nor skips an hour
                ts = datetime.strptime(m.group(1), '%Y-%m-%d %H:%M:%S') - timedelta(hours=int(m.group(2)))
                src, msg = m.group(3), m.group(4)
            else:
                m = RX_BSD.match(line)
                if m:
                    month = datetime.strptime(m.group(1)[:3], '%b').month
                    if last_month is not None and last_month - month > 6:  # Dec -> Jan wrap; a late line is not a wrap
                        year += 1
                    last_month = month
                    ts = datetime.strptime(f'{year} {m.group(1)}', '%Y %b %d %H:%M:%S')
                    src, msg = m.group(2), m.group(3)
            if m:
                if last_ts and ts < last_ts:  # out-of-order line; keep stream monotone
                    ts = last_ts
                last_ts = ts
                if cur:
                    yield cur
                cur = [ts, f'{base}:{src}', msg]
            elif cur and line.strip():
                cur[2] += ' ' + line.strip()
    if cur:
        yield cur


SOURCE_FROM_FILE = False  # --source-from-file: use the file name as the source (when the export's source field is unusable)


def parse_jsonl(path: str):
    """Yield (datetime, source, message) from JSONL(.gz) rows {"t": iso8601, "s": source, "m": message}."""
    import gzip
    opener = gzip.open if path.endswith('.gz') else open
    fsrc = 'file:' + path.rsplit('/', 1)[-1].split('.')[0]
    with opener(path, 'rt', encoding='utf-8', errors='replace') as f:
        for line in f:
            r = json.loads(line)
            yield (datetime.fromisoformat(r['t'].replace('Z', '+00:00')).replace(tzinfo=None),
                   fsrc if SOURCE_FROM_FILE else r['s'], r['m'])


def mask(msg: str, enabled: bool) -> str:
    """Whitespace is always normalised (it is tokenisation, not masking); variables are masked when enabled."""
    msg = _WS.sub(' ', msg).strip(' ')
    if not enabled:
        return msg
    for rx, rep in MASKING:
        msg = rx.sub(rep, msg)
    return msg


def new_miner() -> TemplateMiner:
    cfg = TemplateMinerConfig()
    cfg.drain_sim_th = 0.5
    cfg.drain_depth = 4
    cfg.drain_max_children = 100
    cfg.profiling_enabled = False
    return TemplateMiner(config=cfg)


def _r3(x):
    return None if x is None else round(x, 3)


def heaps_slope(points):
    """Least-squares slope of log(distinct) on log(events). ~0 = plateau, ~1 = every event new."""
    pts = [(math.log(e), math.log(d)) for e, d in points if e > 0 and d > 0]
    if len(pts) < 2:
        return None
    mx = sum(x for x, _ in pts) / len(pts)
    my = sum(y for _, y in pts) / len(pts)
    den = sum((x - mx) ** 2 for x, _ in pts)
    return sum((x - mx) * (y - my) for x, y in pts) / den if den else None


def run(paths, release_hours: float, warmup_hours: float, masking: bool, year: int, established_hours: float = 168.0):
    if all('.jsonl' in p for p in paths):
        # each export is already in @timestamp order: stream-merge instead of loading everything
        import heapq
        stream = heapq.merge(*(parse_jsonl(p) for p in paths), key=lambda e: e[0])
    else:
        events = []
        for p in paths:
            events.extend(parse_jsonl(p) if '.jsonl' in p else parse(p, year))
        events.sort(key=lambda e: e[0])  # merge files by time (stable within a file)
        stream = iter(events)
    first = next(stream, None)
    if first is None:
        sys.exit('no events parsed')
    t0 = first[0]
    import itertools
    stream = itertools.chain([first], stream)
    src_counts = Counter()
    n_events = 0

    miners: dict[str, TemplateMiner] = {}
    frozen: dict[str, TemplateMiner] = {}
    dirty: set[str] = set()
    next_release = release_hours
    hourly = defaultdict(lambda: Counter())
    new_fp_by_src_hour = defaultdict(Counter)
    curve = []  # (events seen, distinct fingerprints) sampled
    distinct = 0
    changed = 0
    src_first: dict[str, float] = {}
    est = Counter()          # events / hits / new_fp from ESTABLISHED sources (first seen > established_hours ago)
    est_new_by_src_hour = defaultdict(Counter)
    # R10: a generalization widens an existing template under the same id, so a cached rule now covers text nobody
    # decided on. Count it as a decision event next to new fingerprints.
    gen_by_src = Counter()
    dec_by_src_hour = defaultdict(Counter)       # new fingerprints + generalizations
    est_dec_by_src_hour = defaultdict(Counter)

    last_ts = t0
    for i, (ts, src, msg) in enumerate(stream):
        n_events = i + 1
        last_ts = ts
        src_counts[src] += 1
        h = (ts - t0).total_seconds() / 3600.0
        while h >= next_release:  # release: nodes get the central state
            for s in dirty:
                frozen[s] = copy.deepcopy(miners[s])
            dirty.clear()
            next_release += release_hours
        hb = int(h)
        established = (h - src_first.setdefault(src, h)) > established_hours
        m = mask(msg, masking)
        snap = frozen.get(src)
        hit = snap is not None and snap.match(m) is not None
        hourly[hb]['events'] += 1
        if i % 5000 == 0:  # sample on every event (hit or miss), not just misses
            curve.append((i + 1, distinct))
        if established:
            est['events'] += 1
            est['hits'] += hit
        if hit:
            hourly[hb]['hits'] += 1
            continue
        # miss -> holding -> central miner learns
        miner = miners.setdefault(src, new_miner())
        res = miner.add_log_message(m)
        dirty.add(src)
        if res['change_type'] == 'cluster_created':
            distinct += 1
            hourly[hb]['new_fp'] += 1
            new_fp_by_src_hour[src][hb] += 1
            dec_by_src_hour[src][hb] += 1
            if established:
                est_dec_by_src_hour[src][hb] += 1
                est['new_fp'] += 1
                est_new_by_src_hour[src][hb] += 1
        elif res['change_type'] == 'cluster_template_changed':
            changed += 1
            hourly[hb]['template_changed'] += 1
            gen_by_src[src] += 1
            dec_by_src_hour[src][hb] += 1
            if established:
                est['generalized'] += 1
                est_dec_by_src_hour[src][hb] += 1
    curve.append((n_events, distinct))

    span_h = max(hourly) + 1
    pw = [hourly[h] for h in range(span_h) if h >= warmup_hours]
    pw_events = sum(c['events'] for c in pw)
    pw_hits = sum(c['hits'] for c in pw)
    second_half = [p for p in curve if p[0] >= n_events / 2]
    max_new_per_src_hour = {s: max((v for hh, v in c.items() if hh >= warmup_hours), default=0)
                            for s, c in new_fp_by_src_hour.items()}
    worst_src = max(max_new_per_src_hour.items(), key=lambda kv: kv[1], default=(None, 0))
    days = math.ceil(span_h / 24)
    new_fp_per_day = [sum(hourly[h]['new_fp'] for h in range(d * 24, min((d + 1) * 24, span_h))) for d in range(days)]
    changed_per_day = [sum(hourly[h]['template_changed'] for h in range(d * 24, min((d + 1) * 24, span_h))) for d in range(days)]

    end_h = (last_ts - t0).total_seconds() / 3600.0
    est_srcs = [s for s, f0 in src_first.items() if end_h - f0 > established_hours]
    est_days = sum(end_h - src_first[s] - established_hours for s in est_srcs) / 24.0
    worst_dec = max(((s, max((v for hh, v in c.items() if hh >= warmup_hours), default=0))
                     for s, c in dec_by_src_hour.items()), key=lambda kv: kv[1], default=(None, 0))
    hit_rate = 100.0 * pw_hits / pw_events if pw_events else None
    h1_hit = hit_rate is not None and hit_rate >= 99.0
    h1_rate = worst_src[1] <= 20
    return {
        'inputs': paths, 'masking': masking, 'release_hours': release_hours, 'warmup_hours': warmup_hours,
        'events': n_events, 'span_days': round(span_h / 24, 1), 'sources': len(src_counts),
        'top_sources_by_events': src_counts.most_common(5),
        'distinct_fingerprints': distinct,
        'fingerprints_per_source': sorted(((s, len(m.drain.clusters)) for s, m in miners.items()), key=lambda kv: -kv[1])[:8],
        'template_generalizations': changed,
        'post_warmup_hit_rate_pct': round(hit_rate, 3) if hit_rate is not None else None,
        'max_new_fp_one_source_one_hour_post_warmup': worst_src,
        # None = UNKNOWN (too few points or no growth to fit), never folded into 0
        'heaps_slope_second_half': _r3(heaps_slope(second_half)),
        'heaps_slope_all': _r3(heaps_slope(curve)),
        'curve_points': len(curve),
        'new_fp_per_day': new_fp_per_day,
        'template_generalizations_per_day': changed_per_day,
        'established_hours': established_hours,
        'established_sources_hit_rate_pct': round(100.0 * est['hits'] / est['events'], 3) if est['events'] else None,
        'established_sources_new_fp_total': est['new_fp'],
        'established_source_days': round(est_days, 2),
        'established_sources_new_fp_per_source_day': round(est['new_fp'] / est_days, 3) if est_days else None,
        'established_sources_new_fp_per_day': round(est['new_fp'] / (est_days / max(1, len(est_srcs))), 2) if est_days else None,
        'established_sources_max_new_fp_one_source_one_hour': max(((s, max(c.values())) for s, c in est_new_by_src_hour.items()), key=lambda kv: kv[1], default=(None, 0)),
        'per_source': sorted(([s, src_counts[s], len(m.drain.clusters), gen_by_src[s],
                               max((v for hh, v in new_fp_by_src_hour[s].items() if hh >= warmup_hours), default=0)]
                              for s, m in miners.items()), key=lambda r: -r[2])[:40],
        'per_source_columns': ['source', 'events', 'fingerprints', 'generalizations', 'max_new_fp_one_hour_post_warmup'],
        'established_sources_generalizations_total': est['generalized'],
        'established_sources_decision_events_per_source_day': round((est['new_fp'] + est['generalized']) / est_days, 3) if est_days else None,
        'max_decision_events_one_source_one_hour_post_warmup': worst_dec,
        'established_sources_max_decision_events_one_source_one_hour': max(((s, max(c.values())) for s, c in est_dec_by_src_hour.items()), key=lambda kv: kv[1], default=(None, 0)),
        'H1_counting_generalizations(R10)': 'PASS' if (h1_hit and worst_dec[1] <= 20) else 'FAIL',
        'H1_hit_rate_pass(>=99%)': h1_hit,
        'H1_new_fp_rate_pass(<=20/h/source)': h1_rate,
        'H1': 'PASS' if (h1_hit and h1_rate) else 'FAIL',
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('paths', nargs='+')
    ap.add_argument('--release-hours', type=float, default=24.0)
    ap.add_argument('--warmup-hours', type=float, default=24.0)
    ap.add_argument('--no-mask', action='store_true', help='mutation: disable variable masking')
    ap.add_argument('--year', type=int, default=2026, help='year for BSD-style timestamps')
    ap.add_argument('--established-hours', type=float, default=168.0,
                    help='a source counts as established this long after its first event')
    ap.add_argument('--source-from-file', action='store_true', help='JSONL only: source = input file name')
    ap.add_argument('--out')
    a = ap.parse_args()
    global SOURCE_FROM_FILE
    SOURCE_FROM_FILE = a.source_from_file
    r = run(a.paths, a.release_hours, a.warmup_hours, not a.no_mask, a.year, a.established_hours)
    js = json.dumps(r, indent=1)
    if a.out:
        with open(a.out, 'w') as f:
            f.write(js)
    print(js)


if __name__ == '__main__':
    main()
