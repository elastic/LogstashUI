#!/usr/bin/env python3
"""
H2 prep: build the frozen release the way the design does (central drain3 miner over the time-ordered stream), write
it as JSON for the Logstash ruby matcher, and cut a benchmark slice of real events the release has NOT seen.

    uv run python h2_prepare.py OUT_DIR otel_A.jsonl.gz otel_B.jsonl.gz ...

Writes to OUT_DIR (keep it outside the repo, the data is private):
  templates.json   [{"id": int, "tokens": [...]}]  masked template tokens, "<*>" = wildcard
  tree.json        drain3's routing leaves, shipped with the release so nodes pick the same template
  masks.json       masking rules + whitespace class (the node applies exactly these)
  bench.ndjson     {"message": ...} for the last BENCH_N events in time order (held out from the release)
  ref.ndjson       conformance sample: first REF_N held-out events + REF_SYNTH synthetic misses / non-ASCII lines
  reference.json   drain3 match() cluster id (or null) of the FROZEN release for each ref.ndjson line (the oracle)
The release is cut just before the benchmark slice, so held-out events include real misses, as on a node.
Also prints how often a pure-Python port of drain3's lookup (the algorithm the ruby filter ports) agrees with
drain3, separately on hits and on misses.
"""
from __future__ import annotations

import heapq
import json
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '001-fingerprint-cardinality'))
import replay_real_order as rr  # noqa: E402  (masking rules, miner config and JSONL reader are shared)

BENCH_N = 2_000_000
REF_N = 200_000
REF_SYNTH = 4_000  # synthetic conformance lines added to the reference sample


def conformance_sample(msgs, n_synthetic, seed=7):
    """Held-out real lines plus synthetic lines a node matcher must also get right: token-shuffled real lines
    (almost always misses) and non-ASCII variants (accented letters next to digits, non-breaking and ideographic
    spaces) that expose regex and tokeniser differences between Python and Ruby."""
    rnd = random.Random(seed)
    out = list(msgs)
    pool = [m for m in msgs if len(m.split()) >= 3] or list(msgs)
    for k in range(n_synthetic):
        m = rnd.choice(pool)
        kind = k % 4
        if kind == 0:
            toks = m.split()
            rnd.shuffle(toks)
            out.append(' '.join(toks))
        elif kind == 1:
            out.append(m.replace(' ', ' ', 2))
        elif kind == 2:
            out.append('café' + m.replace(' ', ' é', 1))
        else:
            out.append(m.replace(' ', '　 ', 1) + ' ü42ü')
    return out


def export_tree(miner):
    """The node-side lookup structure: {token_count: {"ids": [...], "children": {first_token: [ids]}}}.
    Same leaves drain3 uses with drain_depth 4 (routing on token count, then the first token)."""
    assert miner.drain.max_node_depth == 2, 'export_tree assumes drain_depth 4 (one routing token)'
    tree = {}
    for count, node in miner.drain.root_node.key_to_child_node.items():
        tree[count] = {'ids': list(node.cluster_ids),
                       'children': {tok: list(ch.cluster_ids) for tok, ch in node.key_to_child_node.items()}}
    return tree


class TreeMatcher:
    """Port of drain3 tree_search + fast_match with sim_th 1.0, include_params True (what TemplateMiner.match does)."""

    def __init__(self, templates, tree):
        self.tpl = {t['id']: t['tokens'] for t in templates}
        self.tree = tree

    def match(self, masked: str):
        toks = masked.split()
        n = len(toks)
        node = self.tree.get(str(n))
        if node is None:
            return None
        if n == 0:
            return node['ids'][0] if node['ids'] else None
        if n == 1:
            ids = node['ids']
        else:
            ids = node['children'].get(toks[0])
            if ids is None:
                ids = node['children'].get('<*>')
            if ids is None:
                return None
        best, best_params = None, -1
        for cid in ids:
            tt = self.tpl.get(cid)
            if tt is None:
                continue
            params = 0
            ok = True
            for a, b in zip(tt, toks):
                if a == '<*>':
                    params += 1
                elif a != b:
                    ok = False
                    break
            if ok and params > best_params:  # full similarity required; ties -> more wildcards, first wins
                best, best_params = cid, params
        return best


def merged(paths):
    return heapq.merge(*(rr.parse_jsonl(p) for p in paths), key=lambda e: e[0])


def main():
    out, paths = sys.argv[1], sys.argv[2:]
    os.makedirs(out, exist_ok=True)
    n = sum(1 for _ in merged(paths))  # pass 1: count, so the release can be cut just before the bench slice
    cut = n - BENCH_N
    miner = rr.new_miner()
    tail = []
    for i, (ts, src, msg) in enumerate(merged(paths)):
        if i < cut:
            masked = rr.mask(msg, True)
            if miner.match(masked) is None:  # central learning from misses, as in the replay
                miner.add_log_message(masked)
        else:
            tail.append(msg)  # held out: the release never learned these
    templates = [{'id': c.cluster_id, 'tokens': list(c.log_template_tokens)} for c in miner.drain.clusters]
    tree = export_tree(miner)
    with open(os.path.join(out, 'templates.json'), 'w') as f:
        json.dump(templates, f)
    with open(os.path.join(out, 'tree.json'), 'w') as f:
        json.dump(tree, f)
    with open(os.path.join(out, 'masks.json'), 'w') as f:
        json.dump({'whitespace': rr.WHITESPACE_CLASS, 'rules': [[p, r] for p, r in rr.MASKING_RULES]}, f)
    with open(os.path.join(out, 'bench.ndjson'), 'w') as f:
        for m in tail:
            f.write(json.dumps({'message': m}) + '\n')
    ref_msgs = conformance_sample(tail[:REF_N], REF_SYNTH)
    with open(os.path.join(out, 'ref.ndjson'), 'w') as f:
        for m in ref_msgs:
            f.write(json.dumps({'message': m}) + '\n')
    port = TreeMatcher(templates, tree)
    ref = []
    tally = {'hit': [0, 0], 'miss': [0, 0]}  # [count, port agrees with drain3]
    for m in ref_msgs:
        masked = rr.mask(m, True)
        c = miner.match(masked)
        d = c.cluster_id if c else None
        ref.append(d)
        k = 'hit' if d is not None else 'miss'
        tally[k][0] += 1
        tally[k][1] += port.match(masked) == d
    with open(os.path.join(out, 'reference.json'), 'w') as f:
        json.dump(ref, f)

    def pct(k):
        return round(100 * tally[k][1] / tally[k][0], 3) if tally[k][0] else None
    print(json.dumps({'stream_events': n, 'release_cut_at_event': cut, 'templates': len(templates),
                      'bench_events': len(tail), 'ref_events': len(ref),
                      'ref_drain3_hits': tally['hit'][0], 'ref_drain3_misses': tally['miss'][0],
                      'port_agreement_on_hits_pct': pct('hit'), 'port_agreement_on_misses_pct': pct('miss')},
                     indent=1))


if __name__ == '__main__':
    main()
