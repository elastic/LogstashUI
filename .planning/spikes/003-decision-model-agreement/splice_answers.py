"""Replace some fingerprints' answers in an answers file with a rerun's answers.

  python splice_answers.py OLD.jsonl NEW.jsonl OUT.jsonl

Every fingerprint in NEW replaces all of its rows in OLD; every other row of OLD is kept, in order, then NEW's rows
are appended. NEW must hold the same number of rows per fingerprint as OLD did, OUT must not exist."""
import collections, json, os, sys


def splice(old, new):
    fps = {r['fingerprint'] for r in new}
    per = lambda rows: collections.Counter(r['fingerprint'] for r in rows)
    po, pn = per(old), per(new)
    bad = {fp: (po[fp], pn[fp]) for fp in fps if po[fp] != pn[fp]}
    if bad:
        raise ValueError(f'row counts differ (old, new): {bad}')
    return [r for r in old if r['fingerprint'] not in fps] + new


def main(argv=None):
    old_p, new_p, out_p = (argv or sys.argv[1:])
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
