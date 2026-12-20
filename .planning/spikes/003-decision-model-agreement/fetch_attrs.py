"""For each OTel fingerprint in the H3 fixture, fetch recent records whose body matches its template and render up
to 6 examples as one line each: body + record attributes. Labels and fingerprints are unchanged.

Examples are the most recent matching records whose rendered line differs. Lines that differ only in an id-like
value (an attribute that is different on every matched record) still count as different examples; the stats report
how many remain once id-like values are ignored (`signatures`), so that weaker diversity is visible. Each example's
body (first 2000 chars, what the template was mined from) is kept in `example_bodies`, so the match can be checked
later even though the rendered line cuts the body at 600.

  python fetch_attrs.py [--out PATH] [--force]

The output defaults to the fixture's name with `-attrs` added. An existing file is never overwritten without
--force: it is the record of the inputs behind any answers produced from it."""
import argparse, json, os, re, sys

FX = os.environ.get("H3_FIXTURE", os.path.expanduser("~/Documents/Claude/Claude/LogstashUI/h3-labelled-set-2026-12-19.json"))
KEEP = ('severity_text', 'scope.name', 'event_name')
MAX_KEYS, MAX_VALUE, MAX_BODY, MAX_PHRASE, MATCH_CHARS = 20, 120, 600, 200, 2000
PAGE, MAX_PAGES, N_EXAMPLES = 300, 5, 6
INDEX, KEEP_ALIVE = 'logs-generic.otel-*', '2m'
# The miner's masks: Drain's <*> plus the masking rules' names (001/replay_real_order.py MASKING_RULES). Only these:
# a literal <TAG> in a template is text, not a mask. None spans whitespace, and none matches an empty string.
MASK_NAMES = ('IP', 'UUID', 'HEX', 'PID', 'NUM', 'PATH')
MASK = re.compile(r'<\*>|<(?:' + '|'.join(MASK_NAMES) + r')>')
WORD = re.compile(r'[A-Za-z0-9]')


def flat(d, p=''):
    for k, v in d.items():
        if isinstance(v, dict): yield from flat(v, p + k + '.')
        else: yield p + k, v


def label_fields(item):
    """Attribute names a 'yes:attribute <name>' sensitive label points at; shown first so the key cap never drops them."""
    s = ((item.get('labels') or {}).get('sensitive') or '').strip()
    return [s.split(None, 1)[1]] if s.startswith('yes:attribute ') else []


def resolve_label(name, keys):
    """The rendered attribute keys a label's attribute name refers to. Labels name attributes loosely: the exact key
    if there is one, else keys that add a namespace (`app.email.recipient` for `email.recipient`), a leading `@`
    (`@OrderResult`), or are inside the named object (`OrderResult.id` for `OrderResult`)."""
    if name in keys:
        return [name]
    return [k for k in keys if (b := k.lstrip('@')) == name or b.endswith('.' + name) or b.startswith(name + '.')]


def render(src, first=()):
    """(line, attribute dict, body, dropped key count). Attributes named in `first` come first, the rest A-Z."""
    body = (src.get('body') or {}).get('text') or ''
    kv = {k: v for k, v in flat(src) if k.startswith('attributes.') or k in KEEP}
    kv = {k.removeprefix('attributes.'): (', '.join(map(str, v)) if isinstance(v, list) else str(v))[:MAX_VALUE]
          for k, v in kv.items()}
    firsts = list(dict.fromkeys(k for n in first for k in sorted(resolve_label(n, kv))))
    order = firsts + sorted(k for k in kv if k not in firsts)
    shown = order[:MAX_KEYS]
    attrs = '; '.join(f'{k}={kv[k]}' for k in shown)
    return f'{body[:MAX_BODY]}  [attributes: {attrs}]', kv, body, len(order) - len(shown)


def phrases(template):
    """Candidate match_phrase prefilters, best first. Each is a run of whole template tokens that hold no mask: a
    literal piece of a token that also holds a mask (`ms` in `<NUM>ms`) is left out, because the index holds the
    whole token (`12ms`). A run is cut to the whole tokens that fit in MAX_PHRASE chars (a token longer than that
    splits the run). Runs with no word in them are dropped: punctuation analyses to no terms and finds nothing."""
    runs, cur = [], []
    for tok in template.split():
        if MASK.search(tok) or len(tok) > MAX_PHRASE:
            if cur: runs.append(cur)
            cur = []
        else:
            cur.append(tok)
    if cur: runs.append(cur)
    out = []
    for run in runs:
        s = ''
        for tok in run:
            if len(s) + len(tok) + (1 if s else 0) > MAX_PHRASE: break
            s = f'{s} {tok}' if s else tok
        if WORD.search(s) and s not in out:
            out.append(s)
    return sorted(out, key=len, reverse=True)


def tmpl_regex(t):
    """A mask stands for a non-empty part of one whitespace-delimited token: it may not swallow whitespace, and a
    token that is only a mask cannot be empty (Drain tokens never are)."""
    toks = [r'\S+?'.join(re.escape(p) for p in MASK.split(tok)) for tok in t.split()]
    return re.compile(r'^\s*' + r'\s+'.join(toks) + r'\s*$')


def matches(rx, body):
    return bool(rx.match(body[:MATCH_CHARS]))      # templates were mined from the first 2000 chars


def pick(rows, n=N_EXAMPLES):
    """First n rendered lines that differ, most recent first, with their bodies. Also returns how many of them still
    differ once id-like attributes are ignored, and those attribute names. Id-like: present and different on every
    matched record (at least 3)."""
    vals = {}
    for _, kv, _, _ in rows:
        for k, v in kv.items(): vals.setdefault(k, []).append(v)
    idlike = sorted(k for k, v in vals.items() if len(rows) >= 3 and len(v) == len(rows) and len(set(v)) == len(rows))
    seen, ex, bodies, sigs = set(), [], [], set()
    for line, kv, body, _ in rows:
        if line not in seen and len(ex) < n:
            seen.add(line); ex.append(line); bodies.append(body[:MATCH_CHARS])
            sigs.add((body[:MAX_BODY], tuple(sorted((k, v) for k, v in kv.items() if k not in idlike))))
    return ex, bodies, len(sigs), idlike


def collect(es, it):
    """Matching rows for one fingerprint and the stats behind them. Tries each candidate phrase until one yields
    records that match the template (then the service alone): a phrase other templates share can fill every page
    with their records while a rarer phrase finds this one's. Pages back through up to MAX_PAGES*PAGE records until
    N_EXAMPLES distinct lines match, so a common phrase cannot hide older matches behind the first page.

    Every search reads one point in time, paged with search_after. The lab index is still ingesting: paging it by
    `from` let new records push older ones onto the next page, so a record came back twice, which inflated `matched`
    and hid id-like attributes (a repeated id is no longer different on every record)."""
    svc, rx, first = it['fingerprint'].split(':')[1], tmpl_regex(it['template']), label_fields(it)
    base = [{'term': {'resource.attributes.service.name': svc}}, {'range': {'@timestamp': {'gte': 'now-14d'}}}]
    cands = phrases(it['template']) + ['']
    pit = es.call('POST', f'/{INDEX}/_pit?keep_alive={KEEP_ALIVE}')['id']
    tries = []
    try:
        for tried, ph in enumerate(cands, 1):
            q = {'bool': {'filter': base + ([{'match_phrase': {'body.text': ph}}] if ph else [])}}
            rows, scanned, total, after = [], 0, 0, None
            for _ in range(MAX_PAGES):
                body = {'size': PAGE, 'track_total_hits': True, 'query': q, 'pit': {'id': pit, 'keep_alive': KEEP_ALIVE},
                        'sort': [{'@timestamp': 'desc'}, {'_shard_doc': 'desc'}], '_source': ['body', 'attributes', *KEEP]}
                if after is not None:
                    body['search_after'] = after
                r = es.call('POST', '/_search', body)
                pit = r.get('pit_id') or pit
                hits = r['hits']['hits']; total = r['hits']['total']['value']; scanned += len(hits)
                rows += [x for x in (render(h['_source'], first) for h in hits) if matches(rx, x[2])]
                if len({x[0] for x in rows}) >= N_EXAMPLES or len(hits) < PAGE:
                    break
                after = hits[-1]['sort']
            tries.append({'phrase_chars': len(ph), 'total': total, 'scanned': scanned, 'matched': len(rows)})
            if rows:
                break
    finally:
        try:
            es.call('DELETE', '/_pit', {'id': pit})
        except Exception as e:   # it expires after KEEP_ALIVE: a failed close must not lose the rows or hide the real error
            print(json.dumps({'fingerprint': it['fingerprint'], 'warning': f'PIT close failed: {type(e).__name__}'}),
                  file=sys.stderr)
    return rows, {'phrase_chars': len(ph), 'phrases_tried': tried, 'total': total, 'scanned': scanned,
                  'matched': len(rows), 'tries': tries}


def check(it):
    """Per example: 'ok' if its body matches the template, 'fails' if not, 'unchecked' if only the rendered line
    (body cut at MAX_BODY) is stored and it is too long to tell."""
    rx, bodies, out = tmpl_regex(it['template']), it.get('example_bodies'), []
    for i, line in enumerate(it['examples']):
        if bodies:
            body = bodies[i]
        else:
            body = line.split('  [attributes: ', 1)[0]
            if len(body) >= MAX_BODY:
                out.append('unchecked'); continue
        out.append('ok' if matches(rx, body) else 'fails')
    return out


def apply(it, ex, bodies=None):
    """Set the item's examples, keeping the body-only baseline even when the input fixture already has attributes."""
    it.setdefault('examples_body_only', it['examples'])
    it.pop('examples_attrs_missing', None); it.pop('example_bodies', None)
    if ex:
        it['examples'] = ex
        if bodies: it['example_bodies'] = bodies
    else:
        it['examples'] = it['examples_body_only']; it['examples_attrs_missing'] = True


def write_json(path, obj):
    """Write whole or not at all: a crash mid-write must not leave a half fixture where a good one was."""
    tmp = f'{path}.part'
    with open(tmp, 'w') as fh:
        json.dump(obj, fh, indent=1)
    os.replace(tmp, path)


def default_out(fx):
    root, ext = os.path.splitext(fx)
    return root + '-attrs' + ext


def load_es():
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '001-fingerprint-cardinality', 'lab_export'))
    import es
    return es


def fetch_item(es, it):
    rows, st = collect(es, it)
    ex, bodies, sigs, idlike = pick(rows)
    apply(it, ex, bodies)
    return {'fingerprint': it['fingerprint'], **st, 'examples': len(ex), 'signatures': sigs, 'idlike': idlike,
            'max_dropped_keys': max((r[3] for r in rows), default=0)}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default=os.environ.get('H3_ATTRS_OUT') or default_out(FX))
    ap.add_argument('--force', action='store_true', help='overwrite an existing output file')
    a = ap.parse_args(argv)
    if os.path.exists(a.out) and not a.force:
        sys.exit(f'{a.out} exists; it records the inputs behind earlier answers. Use --out NEW or --force.')
    es = load_es()
    with open(FX) as fh:
        fx = json.load(fh)
    stats = [fetch_item(es, it) for it in fx if it['fingerprint'].startswith('otel:')]
    write_json(a.out, fx)
    for s in stats: print(json.dumps(s))
    print('no examples (fingerprint, total, scanned, matched):',
          [(s['fingerprint'], s['total'], s['scanned'], s['matched']) for s in stats if not s['examples']])


if __name__ == '__main__':
    main()
