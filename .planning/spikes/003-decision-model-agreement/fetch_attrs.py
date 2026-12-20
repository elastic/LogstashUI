"""For each OTel fingerprint in the H3 fixture, fetch recent records whose body matches its template and render up
to 6 attribute-diverse examples as one line each: body + record attributes. Labels and fingerprints are unchanged."""
import json, os, re, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '001-fingerprint-cardinality', 'lab_export'))
import es
FX = os.environ.get("H3_FIXTURE", os.path.expanduser("~/Documents/Claude/Claude/LogstashUI/h3-labelled-set-2026-12-19.json"))
OUT = os.environ.get("H3_ATTRS_OUT", FX.replace(".json", "-attrs.json"))
KEEP = ('severity_text', 'scope.name', 'event_name')

def flat(d, p=''):
    for k, v in d.items():
        if isinstance(v, dict): yield from flat(v, p + k + '.')
        else: yield p + k, v

def render(src):
    body = (src.get('body') or {}).get('text') or ''
    kv = {k: v for k, v in flat(src) if k.startswith('attributes.') or k in KEEP}
    kv = {k.removeprefix('attributes.'): (', '.join(map(str, v)) if isinstance(v, list) else str(v))[:120] for k, v in sorted(kv.items())}
    attrs = '; '.join(f'{k}={v}' for k, v in list(kv.items())[:20])
    return f'{body[:600]}  [attributes: {attrs}]', tuple(sorted(k for k in kv if k not in KEEP)), body

MASK = re.compile(r'<\*>|<[A-Z]+>')               # drain masks: <*>, <NUM>, <IP>, ...

def tmpl_regex(t):
    toks = [r'.*?'.join(re.escape(p) for p in MASK.split(tok)) for tok in t.split()]
    return re.compile(r'^\s*' + r'\s+'.join(toks) + r'\s*$', re.S)

fx = json.load(open(FX)); stats = []
for it in fx:
    if not it['fingerprint'].startswith('otel:'): continue
    svc = it['fingerprint'].split(':')[1]
    chunks = sorted((c.strip() for c in MASK.split(it['template'])), key=len, reverse=True)
    q = {'bool': {'filter': [{'term': {'resource.attributes.service.name': svc}}, {'range': {'@timestamp': {'gte': 'now-14d'}}}]
                  + ([{'match_phrase': {'body.text': chunks[0][:200]}}] if chunks and chunks[0] else [])}}
    hits = es.call('POST', '/logs-generic.otel-*/_search', {'size': 300, 'query': q, 'sort': [{'@timestamp': 'desc'}],
                    '_source': ['body', 'attributes', *KEEP]})['hits']['hits']
    rx = tmpl_regex(it['template'])
    rows = [render(h['_source']) for h in hits]
    rows = [r for r in rows if rx.match(r[2][:2000])]   # templates were mined from the first 2000 chars
    seen, ex = set(), []
    for line, keys, _ in rows:                        # prefer different values first, then fill
        if line not in seen and len(ex) < 6:
            seen.add(line); ex.append(line)
    stats.append((it['fingerprint'], len(hits), len(rows), len(ex), len(set(ex))))
    if ex:
        it['examples_body_only'] = it['examples']; it['examples'] = ex
    else:
        it['examples_attrs_missing'] = True
json.dump(fx, open(OUT, 'w'), indent=1)
for s in stats: print('%-28s hits=%3d matched=%3d examples=%d distinct=%d' % s)
print('no match:', [s[0] for s in stats if s[3] == 0])
