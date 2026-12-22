"""Replace some fingerprints' answers in an answers file with a rerun's answers.

  python splice_answers.py OLD.jsonl NEW.jsonl OUT.jsonl

Every fingerprint in NEW replaces all of its rows in OLD; every other row of OLD is kept, in order, then NEW's rows
are appended. For each of those fingerprints NEW must hold exactly the (draw, run) calls OLD did, each once: a count
alone would let a repeated call stand in for a missing one and skew stability. OUT must not exist."""
import collections, json, os, sys


def key(r):
    return r['fingerprint'], r.get('draw'), r.get('run')


def splice(old, new):
    fps = {r['fingerprint'] for r in new}
    ko = collections.Counter(key(r) for r in old if r['fingerprint'] in fps)
    kn = collections.Counter(key(r) for r in new)
    bad = sorted({k[0] for k in (ko - kn) + (kn - ko)} | {k[0] for k, n in kn.items() if n > 1}
                 | {k[0] for k, n in ko.items() if n > 1})
    if bad:
        raise ValueError(f'(draw, run) calls differ between old and new, or repeat, for: {bad}')
    return [r for r in old if r['fingerprint'] not in fps] + new


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 3:
        sys.exit(__doc__.split('\n\n')[1])
    old_p, new_p, out_p = argv
    if os.path.exists(out_p):
        sys.exit(f'{out_p} exists')
    def rd(p):
        with open(p) as fh:
            return [json.loads(l) for l in fh if l.strip()]
    rows = splice(rd(old_p), rd(new_p))
    with open(out_p + '.part', 'w') as f:
        for r in rows: f.write(json.dumps(r) + '\n')
    os.replace(out_p + '.part', out_p)
    print(out_p, len(rows))


if __name__ == '__main__':
    main()
