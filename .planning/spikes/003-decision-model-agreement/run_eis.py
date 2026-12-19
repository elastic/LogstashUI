#!/usr/bin/env python3
"""Ask the EIS decision model about every fingerprint in the H3 fixture; write answers in score.py's shape.

One call per fingerprint x draw x run (3 x 3). A draw is a different pair of the 6 stored example lines. Each call
asks, in one request:
  flow_<name>  a predicate per flow ("Is this kind of event: <description>?")
  flow         one choice over all flows
  sensitive    a predicate
The request format was found by probing the API (vault: elastic/eis-decision-models-2026-12-17.md).

The key comes from lab_export/es.py's config and is never printed. Raw responses go to --raw for debugging.
EIS runs in AWS us-east-1: the fixture's example lines (lab demo data) are sent there.
"""
import argparse, json, sys, time, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / '001-fingerprint-cardinality' / 'lab_export')]   # -I drops HERE
import es  # noqa: E402  (reads the key; never prints it)
from score import FLOW_ORDER  # noqa: E402

FLOWS = {   # the stand-in flow descriptions from the H3 draft (vault), in precedence order
    'security': 'Authentication, authorization, sessions, privileged commands, configuration changes, certificate '
                'or trust problems, scanner or probe traffic',
    'synthetic': 'Produced by a load generator, synthetic monitor or test harness',
    'ops': 'Errors, failures, degradations, and recoveries from them, in services or the network (links, routing '
           'adjacencies)',
    'business': 'A business step happened: order placed, payment charged, item added, shipment, email sent',
    'access': 'One line per served request (proxy or server access log)',
    'platform': 'Routine lifecycle (start, stop, shutdown), housekeeping, periodic jobs, version banners',
    'debug': 'Developer detail with no operational meaning',
}
assert list(FLOWS) == FLOW_ORDER
SENSITIVE = ('Can log events of this kind carry personal or payment data: an email address, card number, person\'s '
             'name, postal address, user or session ID, or an end user\'s IP address?')
DRAWS, RUNS = 3, 3


def request_body(item, draw):
    ex = item['examples'][2 * draw: 2 * draw + 2] or item['examples'][:2]
    text = (f"Log source: {item['source']}\nMessage template (variables masked): {item['template']}\n"
            + ''.join(f'Example line {i + 1}: {e}\n' for i, e in enumerate(ex)))
    qs = {f'flow_{f}': {'type': 'predicate', 'instructions': f'Is this kind of log event the following: {d}?'}
          for f, d in FLOWS.items()}
    qs['flow'] = {'type': 'choice', 'instructions': 'Which processing flow is this kind of log event for?',
                  'choices': FLOWS}
    qs['sensitive'] = {'type': 'predicate', 'instructions': SENSITIVE}
    return {'input': text, 'task_settings': {'questions': qs}}


def chat_body(item, draw):
    """Chat models can't take decision questions: ask for the same answers as JSON. Their probabilities are the
    model's own estimate, not computed scores; say so wherever results are compared."""
    d = request_body(item, draw)['input']
    flows = '\n'.join(f'- {f}: {desc}' for f, desc in FLOWS.items())
    prompt = f"""You classify kinds of log events for a log pipeline. Answer only from the information given.

{d}
Processing flows (name: the data each is for):
{flows}

Questions:
1. For EACH flow, the probability (0 to 1) that this kind of log event fits that flow's description. Several can fit.
2. The single best flow, and your confidence (0 to 1).
3. The probability (0 to 1) for: {SENSITIVE}

Reply with JSON only, no prose and no code fences, exactly in this shape:
{{"flows": {{{', '.join(f'"{f}": 0.0' for f in FLOWS)}}}, "flow": "<one flow name>", "flow_confidence": 0.0, "sensitive": 0.0}}"""
    return {'input': prompt}


def parse_chat(text):
    t = text.strip()
    if t.startswith('```'):
        t = t.strip('`').split('\n', 1)[1] if '\n' in t else t
    j = json.loads(t[t.index('{'): t.rindex('}') + 1])
    flows = {f: float(j['flows'][f]) for f in FLOWS}            # KeyError if a flow is missing: never fill one in
    if j['flow'] not in FLOWS:
        raise ValueError(f"unknown flow {j['flow']!r}")
    return {'decision': {'answers': {
        **{f'flow_{f}': {'probability': p} for f, p in flows.items()},
        'flow': {'choice': j['flow'], 'confidence': float(j['flow_confidence']),
                 'probabilities': [{'value': f, 'probability': flows[f]} for f in FLOWS]},
        'sensitive': {'probability': float(j['sensitive'])}}}, 'chat_text': text}


def post(endpoint, body, tries=6):
    data = json.dumps(body).encode()
    for t in range(tries):
        task = 'completion' if endpoint.endswith('-completion') else 'decision'
        req = urllib.request.Request(f'{es.ES}/_inference/{task}/{endpoint}', method='POST', data=data,
                                     headers={'Authorization': 'ApiKey ' + es.KEY, 'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (429, 502, 503, 504) and t < tries - 1:
                time.sleep(2 ** t)
                continue
            raise RuntimeError(f'HTTP {e.code}: {e.read()[:300]!r}') from None
        except urllib.error.URLError:
            if t < tries - 1:
                time.sleep(2 ** t)
                continue
            raise


def to_answer(fp, draw, run, resp):
    a = resp['decision']['answers']
    return {'fingerprint': fp, 'draw': draw, 'run': run,
            'flow_predicates': {f: a[f'flow_{f}']['probability'] for f in FLOWS},
            'flow_choice': {'choice': a['flow']['choice'], 'confidence': a['flow']['confidence']},
            'flow_choice_probabilities': {p['value']: p['probability'] for p in a['flow']['probabilities']},
            'sensitive': a['sensitive']['probability'], 'sensitive_where': None}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('fixture'); ap.add_argument('out')
    ap.add_argument('--endpoint', default='.jina-decision-v1_decision',
                    help='a *_decision endpoint, or a *-completion chat endpoint (asked for JSON)')
    ap.add_argument('--raw', help='also write raw responses (JSONL) here')
    ap.add_argument('--limit', type=int, help='only the first N fingerprints (smoke test)')
    ap.add_argument('--workers', type=int, default=3, help='parallel calls; the model allows 600 a minute')
    a = ap.parse_args()
    fixture = json.load(open(a.fixture))[: a.limit]
    jobs = [(it, d, r) for it in fixture for d in range(DRAWS) for r in range(RUNS)]

    def one(job):
        it, d, r = job
        t0 = time.time()
        if a.endpoint.endswith('-completion'):
            for attempt in range(3):                            # a malformed reply is retried, never filled in
                raw = post(a.endpoint, chat_body(it, d))
                try:
                    resp = parse_chat(raw['completion'][0]['result'])
                    break
                except (ValueError, KeyError, TypeError) as e:
                    if attempt == 2:
                        raise RuntimeError(f"{it['fingerprint']}: unparseable chat reply: {e}") from None
        else:
            resp = post(a.endpoint, request_body(it, d))
        return to_answer(it['fingerprint'], d, r, resp), resp, time.time() - t0

    t0 = time.time()
    with ThreadPoolExecutor(a.workers) as pool, open(a.out, 'w') as out, \
            (open(a.raw, 'w') if a.raw else open('/dev/null', 'w')) as raw:
        lat = []
        for ans, resp, dt in pool.map(one, jobs):   # map keeps order and re-raises the first failure
            out.write(json.dumps(ans) + '\n'); raw.write(json.dumps({'fingerprint': ans['fingerprint'], **resp}) + '\n')
            lat.append(dt)
    lat.sort()
    print(f'{len(jobs)} calls to {a.endpoint} in {time.time() - t0:.1f}s; latency p50 {lat[len(lat) // 2]:.2f}s '
          f'p95 {lat[int(len(lat) * .95)]:.2f}s', file=sys.stderr)


if __name__ == '__main__':
    main()
