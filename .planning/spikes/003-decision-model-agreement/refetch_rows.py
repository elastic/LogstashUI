"""Make the next version of an attrs fixture: re-fetch only the rows whose kept examples fail the template match,
cannot be checked, or do not show the attribute the row's label names; keep every other row as it is, and write a subset fixture of the re-fetched rows for
run_eis.py. Both outputs hold raw log lines: keep them in the vault, never in the repo.

  python refetch_rows.py IN.json OUT.json SUBSET.json [--base BASE.json] [--dry-run]

Labels and notes are taken from --base (the labelled set) when given, so a label change reaches the new version.
Neither output may exist already. A row whose re-fetch finds nothing keeps its previous examples and stays out of
SUBSET. Then run the models on SUBSET.json and splice their answers with
splice_answers.py."""
import argparse, json, os, sys
import fetch_attrs as fa


def shown_keys(line):
    """Attribute names a rendered example line shows. Parsed from the line, so a value holding `; name=` can make
    `name` look shown: good enough for the 120-char values of the lab data, not proof."""
    if '  [attributes: ' not in line:
        return set()
    attrs = line.split('  [attributes: ', 1)[1].removesuffix(']')
    return {p.split('=', 1)[0] for p in attrs.split('; ') if p}


def label_missing(it):
    """Attribute names the row's sensitive label points at that some stored example does not show. Examples rendered
    under an older label put that label's attribute first, so a newly labelled one can be past the key cap."""
    return [n for n in fa.label_fields(it) if any(not fa.resolve_label(n, shown_keys(l)) for l in it['examples'])]


def rows_to_refetch(fx):
    """{fingerprint: {'check': per-example check, 'label_missing': names}} for OTel rows with any example that fails
    or is unchecked, or that does not show an attribute the row's label names. Run it after the labels are set."""
    out = {}
    for it in fx:
        if not it['fingerprint'].startswith('otel:') or it.get('examples_attrs_missing'):
            continue
        c, m = fa.check(it), label_missing(it)
        if m or any(x != 'ok' for x in c):
            out[it['fingerprint']] = {'check': c, 'label_missing': m}
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('inp'); ap.add_argument('out'); ap.add_argument('subset')
    ap.add_argument('--base'); ap.add_argument('--dry-run', action='store_true')
    a = ap.parse_args(argv)
    with open(a.inp) as fh:
        fx = json.load(fh)
    if a.base:                                   # before choosing rows: a new label can be the reason to re-fetch
        with open(a.base) as fh:
            base = {it['fingerprint']: it for it in json.load(fh)}
        for it in fx:
            it['labels'], it['note'] = base[it['fingerprint']]['labels'], base[it['fingerprint']].get('note', '')
    todo = rows_to_refetch(fx)
    for fp, why in todo.items():
        c = why['check']
        print(json.dumps({'fingerprint': fp, 'fails': c.count('fails'), 'unchecked': c.count('unchecked'), 'of': len(c),
                          'label_missing': why['label_missing']}))
    if a.dry_run:
        return todo
    for p in (a.out, a.subset):
        if os.path.exists(p):
            sys.exit(f'{p} exists; write a new version instead.')
    es = fa.load_es()
    done = {}
    for i, it in enumerate(fx):
        if it['fingerprint'] not in todo:
            continue
        prev = json.loads(json.dumps(it))
        print(json.dumps(fa.fetch_item(es, it)))
        if it.get('examples_attrs_missing'):    # nothing in the window now (records age out): keep what it had
            fx[i] = prev
            print(json.dumps({'fingerprint': it['fingerprint'], 'warning': 'no matching records; kept previous examples'}))
            continue
        done[it['fingerprint']] = todo[it['fingerprint']]
        if label_missing(it):
            print(json.dumps({'fingerprint': it['fingerprint'], 'warning': 'labelled attribute not on every record',
                              'label_missing': label_missing(it)}))
    fa.write_json(a.out, fx)
    fa.write_json(a.subset, [it for it in fx if it['fingerprint'] in done])
    print('re-fetched:', sorted(done), '| kept (nothing found):', sorted(set(todo) - set(done)))
    return done


if __name__ == '__main__':
    main()
