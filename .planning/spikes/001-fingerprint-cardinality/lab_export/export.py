#!/usr/bin/env python3
"""Export (timestamp, source, message) in @timestamp order via PIT + search_after. Read-only.
usage: export.py INDEX DAYS SRC_FIELD[,FALLBACK] MSG_FIELD PREFIX OUT.jsonl.gz"""
import gzip, json, sys, time
sys.path.insert(0, __import__('os').path.dirname(__file__))
import es
index, days, src_fields, msg_field, prefix, out = sys.argv[1], int(sys.argv[2]), sys.argv[3].split(','), sys.argv[4], sys.argv[5], sys.argv[6]
def get(d, path):
    """Resolve a dotted path where any prefix may itself be a literal dotted key (OTel: attributes['service.name'])."""
    if not isinstance(d, dict): return None
    if path in d: return d[path]
    parts = path.split('.')
    for i in range(1, len(parts)):
        head = '.'.join(parts[:i])
        if head in d:
            v = get(d[head], '.'.join(parts[i:]))
            if v is not None: return v
    return None
pit = es.call('POST', f'/{index}/_pit?keep_alive=5m')['id']
body = {'size': 10000, 'pit': {'id': pit, 'keep_alive': '5m'}, '_source': ['@timestamp', msg_field] + src_fields,
        'query': {'bool': {'filter': [{'range': {'@timestamp': {'gte': f'now-{days}d'}}}] + ([{'terms': {src_fields[0]: __import__('os').environ['SERVICES'].split(',')}}] if __import__('os').environ.get('SERVICES') else [])}}, 'sort': [{'@timestamp': 'asc'}, {'_shard_doc': 'asc'}],
        'track_total_hits': False}
n = 0; skipped = 0; t0 = time.time()
with gzip.open(out, 'wt') as f:
    while True:
        r = es.call('POST', '/_search', body)
        hits = r['hits']['hits']
        if not hits: break
        for h in hits:
            s = h['_source']; m = get(s, msg_field)
            if m is None: skipped += 1; continue  # counted and reported, never silent
            if isinstance(m, list): m = ' '.join(map(str, m))
            src = next((get(s, k) for k in src_fields if get(s, k)), 'unknown')
            f.write(json.dumps({'t': s['@timestamp'], 's': f'{prefix}:{src}', 'm': str(m)[:2000]}) + '\n'); n += 1
        body['search_after'] = hits[-1]['sort']; body['pit']['id'] = r.get('pit_id', body['pit']['id'])
        if n % 500000 < 10000: print(f'{n} rows, last {hits[-1]["_source"]["@timestamp"]}, {time.time()-t0:.0f}s', flush=True)
print(f'DONE written={n} skipped_no_message={skipped} ({msg_field} absent) in {time.time()-t0:.0f}s', flush=True)
