"""Make the next version of an attrs fixture: re-fetch only the rows whose kept examples fail the template match
or cannot be checked, keep every other row as it is, and write a subset fixture of the re-fetched rows for
run_eis.py. Both outputs hold raw log lines: keep them in the vault, never in the repo.

  python refetch_rows.py IN.json OUT.json SUBSET.json [--base BASE.json] [--dry-run]

Labels and notes are taken from --base (the labelled set) when given, so a label change reaches the new version.
Neither output may exist already. Then run the models on SUBSET.json and splice their answers with
splice_answers.py."""
import argparse, json, os, sys
import fetch_attrs as fa


def rows_to_refetch(fx):
    """{fingerprint: per-example check} for OTel rows with any example that fails or is unchecked."""
    out = {}
    for it in fx:
        if not it['fingerprint'].startswith('otel:') or it.get('examples_attrs_missing'):
            continue
        c = fa.check(it)
        if any(x != 'ok' for x in c):
            out[it['fingerprint']] = c
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('inp'); ap.add_argument('out'); ap.add_argument('subset')
    ap.add_argument('--base'); ap.add_argument('--dry-run', action='store_true')
    a = ap.parse_args(argv)
    with open(a.inp) as fh:
        fx = json.load(fh)
    todo = rows_to_refetch(fx)
    for fp, c in todo.items():
        print(json.dumps({'fingerprint': fp, 'fails': c.count('fails'), 'unchecked': c.count('unchecked'), 'of': len(c)}))
    if a.dry_run:
        return todo
    for p in (a.out, a.subset):
        if os.path.exists(p):
            sys.exit(f'{p} exists; write a new version instead.')
    if a.base:
        with open(a.base) as fh:
            base = {it['fingerprint']: it for it in json.load(fh)}
        for it in fx:
            it['labels'], it['note'] = base[it['fingerprint']]['labels'], base[it['fingerprint']].get('note', '')
    es = fa.load_es()
    for it in fx:
        if it['fingerprint'] in todo:
            print(json.dumps(fa.fetch_item(es, it)))
            if it.get('examples_attrs_missing'):
                print(json.dumps({'fingerprint': it['fingerprint'], 'warning': 'no matching records; kept body-only'}))
    fa.write_json(a.out, fx)
    fa.write_json(a.subset, [it for it in fx if it['fingerprint'] in todo])
    print('re-fetched:', sorted(todo))
    return todo


if __name__ == '__main__':
    main()
