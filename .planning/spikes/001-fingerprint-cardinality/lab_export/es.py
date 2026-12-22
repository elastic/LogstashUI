#!/usr/bin/env python3
"""Tiny read-only ES client (search, ES|QL, PIT only); reads the key from a conf file and never prints it."""
import configparser, json, sys, urllib.request
import os
# ES_CONF / ES_SECTION pick the key: prefer one scoped to read on logs-*. The default is the broad dev key this spike
# was run with; it is only ever used for _pit, _search and _query (read) calls below.
CONF = os.environ.get('ES_CONF', os.path.expanduser('~/Documents/Claude/Projects/RCA/deploy/deploy-agents.conf'))
SECTION = os.environ.get('ES_SECTION', 'cloud')
cp = configparser.ConfigParser()
if not cp.read(CONF) or SECTION not in cp:
    sys.exit(f'es.py: no [{SECTION}] in {CONF} (set ES_CONF / ES_SECTION)')
ES = cp[SECTION]['url'].replace('.kb.', '.es.'); KEY = cp[SECTION]['key']
READ_ONLY = ('/_search', '/_query', '/_pit')
def call(method, path, body=None):
    if not any(seg in path for seg in READ_ONLY):  # guard: this client only reads
        raise ValueError(f'es.py is read-only; refusing {method} {path}')
    req = urllib.request.Request(ES + path, method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={'Authorization': 'ApiKey ' + KEY, 'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)
def esql(q):
    r = call('POST', '/_query?format=json', {'query': q})
    cols = [c['name'] for c in r['columns']]
    return [dict(zip(cols, row)) for row in r['values']]
if __name__ == '__main__':
    for row in esql(sys.argv[1]): print(row)
