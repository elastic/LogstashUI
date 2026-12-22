#!/usr/bin/env python3
"""
Spike 004 (H4): releases for "flows as data" (D-17), and the oracle that says where every event must go.

A release is a directory release_<seq>/ holding templates.json, tree.json, masks.json, decisions.json and
release.json ({"seq": n}). decisions.json maps a fingerprint (template id as a string) to a full flow row, so one
lookup gives everything the fixed action tail needs. Both arms read this same file: the translate arm as its
dictionary, the snapshot arm as part of its snapshot. Rows are denormalized on purpose: that is what a compiler
for one-lookup enforcement would emit, and it keeps the two arms' parse cost the same.

Release s is derived from the base release (spike 002's frozen drain3 state, 431 templates) like this:
  flow       FLOWS[(base_id + s) % 7]            every release moves every fingerprint, so a stale row is visible
  revoked    (base_id + s) % 13 == 0             no row: the event must go to holding
  renumber   template ids + OFFSET when s is even (snapshot arm only), so templates and decisions change together
             and a template from one release plus a decision from another is a miss, not a silent misroute
  padding    synthetic keys "pad-<i>" up to `rows` decisions in total (table size and parse cost only)
"""
from __future__ import annotations

import json
import os
import zlib

OFFSET = 100_000

_BASE = dict(es_index='', archive_prefix='', redact=[], sample_permille=1000, drop=False, shadow=False)
FLOWS = [
    dict(_BASE, flow='ops', es_index='logs-ops'),
    dict(_BASE, flow='access', es_index='logs-access', archive_prefix='access'),      # composite: ES + archive
    dict(_BASE, flow='cold', archive_prefix='cold'),                                   # archive only
    dict(_BASE, flow='restricted', es_index='logs-restricted', redact=['[attributes][user][email]']),
    dict(_BASE, flow='debug', es_index='logs-debug', sample_permille=100),
    dict(_BASE, flow='noise', es_index='logs-noise', drop=True),                       # dropped before any output
    dict(_BASE, flow='shadow_drop', es_index='logs-shadow', drop=True, shadow=True),   # records, does not act
]
HOLDING = dict(_BASE, flow='holding', es_index='holding')
REDACTED = '[attributes][user][email]'


def offset(seq: int, renumber: bool) -> int:
    return OFFSET if renumber and seq % 2 == 0 else 0


def row_for(base_id: int | None, seq: int) -> dict | None:
    """The flow row release `seq` gives a base template id; None = no row (miss or revoked) -> holding."""
    if base_id is None or (base_id + seq) % 13 == 0:
        return None
    return dict(FLOWS[(base_id + seq) % 7], seq=seq)


def expected(base_id: int | None, seq: int, renumber: bool) -> tuple[str | None, dict]:
    """(fingerprint the node must compute, row it must apply) for an event whose base template is base_id."""
    fp = None if base_id is None else str(base_id + offset(seq, renumber))
    row = row_for(base_id, seq)
    return fp, (row if row is not None else dict(HOLDING, seq=seq))


def keep_after_sample(message: str, permille: int) -> bool:
    """Same rule as logstash/actions.rb: crc32 of the UTF-8 message, mod 1000, below the rate."""
    return permille >= 1000 or zlib.crc32(message.encode('utf-8')) % 1000 < permille


def write_release(base_dir: str, rel_root: str, seq: int, rows: int, renumber: bool) -> str:
    off = offset(seq, renumber)
    with open(os.path.join(base_dir, 'templates.json')) as f:
        templates = json.load(f)
    with open(os.path.join(base_dir, 'tree.json')) as f:
        tree = json.load(f)
    with open(os.path.join(base_dir, 'masks.json')) as f:
        masks = json.load(f)
    templates = [dict(t, id=t['id'] + off) for t in templates]
    tree = {n: {'ids': [i + off for i in node['ids']],
                'children': {tok: [i + off for i in ids] for tok, ids in node['children'].items()}}
            for n, node in tree.items()}
    decisions = {}
    for t in templates:
        r = row_for(t['id'] - off, seq)
        if r is not None:
            decisions[str(t['id'])] = r
    if rows < len(decisions):
        raise ValueError(f'rows={rows} is below the {len(decisions)} real decisions')
    pad = dict(FLOWS[0], seq=seq)
    for i in range(rows - len(decisions)):
        decisions[f'pad-{i}'] = pad
    d = os.path.join(rel_root, f'release_{seq}')
    os.makedirs(d, exist_ok=True)
    for name, obj in (('templates.json', templates), ('tree.json', tree), ('masks.json', masks),
                      ('decisions.json', decisions), ('release.json', {'seq': seq, 'rows': rows})):
        tmp = os.path.join(d, name + '.part')
        with open(tmp, 'w') as f:
            json.dump(obj, f, separators=(',', ':'))
        os.replace(tmp, os.path.join(d, name))
    return d


def point_current(rel_root: str, seq: int) -> None:
    """Host-side symlink swap (used before a container starts; during a run the swap happens in the container)."""
    tmp = os.path.join(rel_root, 'current.tmp')
    if os.path.lexists(tmp):
        os.remove(tmp)
    os.symlink(f'release_{seq}', tmp)
    os.replace(tmp, os.path.join(rel_root, 'current'))
