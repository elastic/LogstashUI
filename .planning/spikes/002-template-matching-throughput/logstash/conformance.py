#!/usr/bin/env python3
"""
Release conformance inside Logstash: does the node matcher (template_match.rb) pick the same template as the central
drain3 miner, line for line, on a held-out sample that contains misses?  And does the check fail when the matcher is
wrong?  Runs the real matcher plus three mutants, each one a single-line edit of template_match.rb.

    python3 conformance.py DATA_DIR OUT.json

DATA_DIR is what h2_prepare.py wrote (templates.json, tree.json, masks.json, ref.ndjson, reference.json). Each run
starts a fresh Logstash 9.5.2 container (podman), 1 worker, pipeline.ordered, and writes one fingerprint per line.
A run that produces no output or the wrong number of lines is FAILED, never a percentage.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

IMAGE = 'docker.elastic.co/logstash/logstash:9.5.2'
HERE = os.path.dirname(os.path.abspath(__file__))
REAL_N = 200_000  # h2_prepare.REF_N: the first REAL_N reference lines are real held-out events, the rest synthetic

# name -> (exact text in template_match.rb, replacement). Each mutant must fail at the assertion named after it.
MUTANTS = {
    'no_routing_fallback': ("ids = node['children'][toks[0]] || node['children'][@wild]",
                            "ids = node['children'][toks[0]]"),                       # expect: hits disagree
    'miss_gets_nearest_fp': ("  best\nend", "  best || ids.first\nend"),               # expect: misses disagree
    # no whitespace fold: tokenises the raw line, as the part 2 matcher did
    'ascii_only_split': ("  m = msg.match?(@not_plain) ? msg.gsub(@ws, ' ') : msg\n", "  m = msg\n"),  # expect: NBSP disagree
}


def conf_text():
    with open(os.path.join(HERE, 'correctness.conf')) as f:
        return f.read().replace('/conf/template_match.rb', '/rb/template_match.rb')


def run(data, rb_dir, n_expected, timeout=600):
    out_dir = tempfile.mkdtemp(prefix='conf_out_')
    os.chmod(out_dir, 0o777)
    name = 'h2conformance'
    subprocess.run(['podman', 'rm', '-f', name], capture_output=True)
    subprocess.run(['podman', 'run', '-d', '--name', name, '-e', 'LS_JAVA_OPTS=-Xms2g -Xmx2g',
                    '-v', f'{data}:/data:ro', '-v', f'{out_dir}:/out', '-v', f'{rb_dir}:/rb:ro', IMAGE,
                    '-f', '/rb/correctness.conf', '--pipeline.workers', '1', '--pipeline.ordered', 'true'],
                   check=True, capture_output=True)
    fp = os.path.join(out_dir, 'fp.txt')
    t0 = time.time()
    try:
        last, stable = -1, 0
        while time.time() - t0 < timeout:
            time.sleep(2)
            n = sum(1 for _ in open(fp)) if os.path.exists(fp) else 0
            running = subprocess.run(['podman', 'inspect', '-f', '{{.State.Running}}', name],
                                     capture_output=True, text=True).stdout.strip() == 'true'
            if n >= n_expected or not running:
                break
            stable = stable + 1 if n == last else 0
            last = n
            if n and stable >= 15:  # no progress for 30 s
                break
        time.sleep(2)
        logs = subprocess.run(['podman', 'logs', name], capture_output=True, text=True).stdout
    finally:
        subprocess.run(['podman', 'rm', '-f', name], capture_output=True)
    lines = open(fp).read().splitlines() if os.path.exists(fp) else []
    shutil.rmtree(out_dir, ignore_errors=True)
    errors = [l[:300] for l in logs.splitlines() if '][ERROR]' in l][:3]
    return lines, errors


def score(ref, lines):
    got = [None if l.startswith('%{') else int(l) for l in lines]
    n = len(ref)

    def agree(idx):
        idx = list(idx)
        return {'n': len(idx), 'agree_pct': round(100 * sum(ref[i] == got[i] for i in idx) / len(idx), 3) if idx else None}
    syn = range(REAL_N, n)
    return {
        'all': agree(range(n)),
        'hits': agree(i for i in range(n) if ref[i] is not None),
        'misses': agree(i for i in range(n) if ref[i] is None),
        'real_lines': agree(range(min(REAL_N, n))),
        'real_line_misses': sum(ref[i] is None for i in range(min(REAL_N, n))),
        'synthetic_shuffled': agree(i for i in syn if (i - REAL_N) % 4 == 0),
        'synthetic_nbsp': agree(i for i in syn if (i - REAL_N) % 4 == 1),
        'synthetic_accent': agree(i for i in syn if (i - REAL_N) % 4 == 2),
        'synthetic_ideographic': agree(i for i in syn if (i - REAL_N) % 4 == 3),
    }


def main():
    data, out = os.path.abspath(sys.argv[1]), sys.argv[2]
    ref = json.load(open(os.path.join(data, 'reference.json')))
    src = open(os.path.join(HERE, 'template_match.rb')).read()
    variants = {'real': src}
    for name, (a, b) in MUTANTS.items():
        if src.count(a) != 1:
            sys.exit(f'mutant {name}: anchor text not found exactly once in template_match.rb')
        variants[name] = src.replace(a, b)
    results = {}
    for name, rb in variants.items():
        d = tempfile.mkdtemp(prefix=f'conf_{name}_')
        os.chmod(d, 0o755)
        with open(os.path.join(d, 'template_match.rb'), 'w') as f:
            f.write(rb)
        with open(os.path.join(d, 'correctness.conf'), 'w') as f:
            f.write(conf_text())
        lines, errors = run(data, d, len(ref))
        shutil.rmtree(d, ignore_errors=True)
        if len(lines) != len(ref):
            results[name] = {'status': 'FAILED', 'reason': f'{len(lines)} output lines for {len(ref)} inputs', 'errors': errors}
        else:
            results[name] = {'status': 'OK', **score(ref, lines)}
        r = results[name]
        print(name, r['status'], {k: (v['agree_pct'] if isinstance(v, dict) else v) for k, v in r.items()
                                  if k not in ('status', 'errors', 'reason')} or r.get('reason'), flush=True)
    with open(out, 'w') as f:
        json.dump({'image': IMAGE, 'ref_lines': len(ref), 'real_lines': min(REAL_N, len(ref)),
                   'mutants': {k: {'from': a, 'to': b} for k, (a, b) in MUTANTS.items()}, 'results': results}, f, indent=1)


if __name__ == '__main__':
    main()
