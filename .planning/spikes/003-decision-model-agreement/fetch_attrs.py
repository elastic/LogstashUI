"""For each OTel fingerprint in the H3 fixture, fetch recent records whose body matches its template and render up
to 6 examples as one line each: body + record attributes. Labels and fingerprints are unchanged.

Examples are the most recent matching records whose rendered line differs. Lines that differ only in an id-like
value (an attribute that is different on every matched record) still count as different examples; the stats report
how many remain once id-like values are ignored (`signatures`), so that weaker diversity is visible.

  python fetch_attrs.py [--out PATH] [--force]

The output defaults to the fixture's name with `-attrs` added. An existing file is never overwritten without
--force: it is the record of the inputs behind any answers produced from it."""
import argparse, json, os, re, sys

FX = os.environ.get("H3_FIXTURE", os.path.expanduser("~/Documents/Claude/Claude/LogstashUI/h3-labelled-set-2026-12-19.json"))
KEEP = ('severity_text', 'scope.name', 'event_name')
MAX_KEYS, MAX_VALUE, MAX_BODY, MAX_PHRASE = 20, 120, 600, 200
MASK = re.compile(r'<\*>|<[A-Z]+>')               # drain masks: <*>, <NUM>, <IP>, ...; none spans whitespace


def flat(d, p=''):
    for k, v in d.items():
        if isinstance(v, dict): yield from flat(v, p + k + '.')
        else: yield p + k, v


def label_fields(item):
    """Attribute names a 'yes:attribute <name>' sensitive label points at; shown first so the key cap never drops them."""
    s = ((item.get('labels') or {}).get('sensitive') or '').strip()
    return [s.split(None, 1)[1]] if s.startswith('yes:attribute ') else []


def render(src, first=()):
    """(line, attribute dict, body, dropped key count). Attributes named in `first` come first, the rest A-Z."""
    body = (src.get('body') or {}).get('text') or ''
    kv = {k: v for k, v in flat(src) if k.startswith('attributes.') or k in KEEP}
    kv = {k.removeprefix('attributes.'): (', '.join(map(str, v)) if isinstance(v, list) else str(v))[:MAX_VALUE]
          for k, v in kv.items()}
    order = [k for k in first if k in kv] + sorted(k for k in kv if k not in first)
    shown = order[:MAX_KEYS]
    attrs = '; '.join(f'{k}={kv[k]}' for k in shown)
    return f'{body[:MAX_BODY]}  [attributes: {attrs}]', kv, body, len(order) - len(shown)


def phrase(template):
    """Longest literal run of the template, cut to whole words of at most MAX_PHRASE chars, for a match_phrase
    prefilter. Cutting mid-word would search for a word that is not in the index and find nothing, and a run with
    no word in it (punctuation only) analyses to no terms and also finds nothing, so runs with a word come first."""
    chunk = max((c.strip() for c in MASK.split(template)), key=lambda c: (bool(re.search(r'[A-Za-z0-9]', c)), len(c)),
                default='')
    if not re.search(r'[A-Za-z0-9]', chunk):
        return ''
    if len(chunk) <= MAX_PHRASE:
        return chunk
    head = chunk[:MAX_PHRASE]
    if chunk[MAX_PHRASE].isspace():
        return head.strip()
    i = head.rfind(' ')
    return head[:i].strip() if i > 0 else ''


def tmpl_regex(t):
    """A mask stands for part of one whitespace-delimited token, so it may not swallow whitespace."""
    toks = [r'\S*?'.join(re.escape(p) for p in MASK.split(tok)) for tok in t.split()]
    return re.compile(r'^\s*' + r'\s+'.join(toks) + r'\s*$')


def pick(rows, n=6):
    """First n rendered lines that differ, most recent first. Also returns how many of them still differ once
    id-like attributes are ignored, and those attribute names. Id-like: present and different on every matched
    record (at least 3)."""
    vals = {}
    for _, kv, _, _ in rows:
        for k, v in kv.items(): vals.setdefault(k, []).append(v)
    idlike = sorted(k for k, v in vals.items() if len(rows) >= 3 and len(v) == len(rows) and len(set(v)) == len(rows))
    seen, ex, sigs = set(), [], set()
    for line, kv, body, _ in rows:
        if line not in seen and len(ex) < n:
            seen.add(line); ex.append(line)
            sigs.add((body[:MAX_BODY], tuple(sorted((k, v) for k, v in kv.items() if k not in idlike))))
    return ex, len(sigs), idlike


def apply(it, ex):
    """Set the item's examples, keeping the body-only baseline even when the input fixture already has attributes."""
    it.setdefault('examples_body_only', it['examples'])
    it.pop('examples_attrs_missing', None)
    if ex:
        it['examples'] = ex
    else:
        it['examples'] = it['examples_body_only']; it['examples_attrs_missing'] = True


def default_out(fx):
    root, ext = os.path.splitext(fx)
    return root + '-attrs' + ext


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default=os.environ.get('H3_ATTRS_OUT') or default_out(FX))
    ap.add_argument('--force', action='store_true', help='overwrite an existing output file')
    a = ap.parse_args(argv)
    if os.path.exists(a.out) and not a.force:
        sys.exit(f'{a.out} exists; it records the inputs behind earlier answers. Use --out NEW or --force.')
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '001-fingerprint-cardinality', 'lab_export'))
    import es
    fx = json.load(open(FX)); stats = []
    for it in fx:
        if not it['fingerprint'].startswith('otel:'): continue
        svc = it['fingerprint'].split(':')[1]
        ph = phrase(it['template'])
        q = {'bool': {'filter': [{'term': {'resource.attributes.service.name': svc}}, {'range': {'@timestamp': {'gte': 'now-14d'}}}]
                      + ([{'match_phrase': {'body.text': ph}}] if ph else [])}}
        hits = es.call('POST', '/logs-generic.otel-*/_search', {'size': 300, 'query': q, 'sort': [{'@timestamp': 'desc'}],
                        '_source': ['body', 'attributes', *KEEP]})['hits']['hits']
        rx, first = tmpl_regex(it['template']), label_fields(it)
        rows = [render(h['_source'], first) for h in hits]
        rows = [r for r in rows if rx.match(r[2][:2000])]   # templates were mined from the first 2000 chars
        ex, sigs, idlike = pick(rows)
        stats.append({'fingerprint': it['fingerprint'], 'hits': len(hits), 'matched': len(rows), 'examples': len(ex),
                      'signatures': sigs, 'idlike': idlike, 'max_dropped_keys': max((r[3] for r in rows), default=0),
                      'phrase_chars': len(ph)})
        apply(it, ex)
    json.dump(fx, open(a.out, 'w'), indent=1)
    for s in stats: print(json.dumps(s))
    print('no examples (fingerprint, hits, matched):', [(s['fingerprint'], s['hits'], s['matched']) for s in stats if not s['examples']])


if __name__ == '__main__':
    main()
