"""fetch_attrs, refetch_rows, splice_answers: which records count as a fingerprint's examples, how they are
rendered and checked, and how a new fixture version and its answers are built. No ES calls: a stub stands in."""
import json, os, re, sys
import pytest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_attrs as fa, refetch_rows as rr, splice_answers as sa


def test_long_phrase_is_cut_to_whole_tokens():
    words = ' '.join(f'word{i:03d}' for i in range(60))           # 479 chars, no masks
    p = fa.phrases(f'{words} <*>')[0]
    assert 0 < len(p) <= fa.MAX_PHRASE
    assert words.startswith(p) and words[len(p)] == ' '            # ends on a whole token


def test_phrase_leaves_out_tokens_that_hold_a_mask():
    assert fa.phrases('took <NUM>ms to load page') == ['to load page', 'took']   # never 'ms to load page'
    assert fa.phrases('user_<NUM> logged in') == ['logged in']


def test_overlong_token_and_punctuation_are_not_phrases():
    assert fa.phrases('x' * 250 + ' hello world <*>') == ['hello world']
    assert fa.phrases('<NUM> %) | <NUM> ab <*>') == ['ab']
    assert fa.phrases('<*> <*>') == []


def test_mask_does_not_cross_tokens():
    rx = fa.tmpl_regex('user <*> logged in')
    assert rx.match('user bob logged in')
    assert not rx.match('user a b c logged in')                    # a different template
    assert not rx.match('user bob\nsmith logged in')             # a newline is whitespace too


def test_masks_inside_a_token_and_whitespace():
    rx = fa.tmpl_regex('took <NUM>ms id=<*> from <IP>')
    assert rx.match('  took 12ms id=abc   from 10.0.0.1 ')
    assert not rx.match('took 12 ms id=abc from 10.0.0.1')


def test_a_mask_cannot_be_empty():
    assert not fa.tmpl_regex('user <*> logged in').match('user  logged in')
    assert not fa.tmpl_regex('id=<*> ok').match('id= ok')
    assert fa.tmpl_regex('id=<*> ok').match('id=7 ok')


def test_mask_names_match_the_miner():
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '001-fingerprint-cardinality',
                            'replay_real_order.py')).read()
    rules = src[src.index('MASKING_RULES = ['):src.index(']\nMASKING =')]
    assert sorted(re.findall(r"'\[?<([A-Z]+)>\]?'\)", rules)) == sorted(fa.MASK_NAMES)


def test_a_literal_tag_is_text_not_a_mask():
    rx = fa.tmpl_regex('got <TAG> from <IP>')
    assert rx.match('got <TAG> from 10.0.0.1') and not rx.match('got X from 10.0.0.1')
    assert fa.phrases('got <TAG> from <IP>') == ['got <TAG> from']


def test_render_flattens_lists_nested_fields_and_caps():
    src = {'body': {'text': 'b' * 700}, 'severity_text': 'INFO', 'scope': {'name': 'sc'}, 'event_name': 'ev',
           'attributes': {'http': {'method': 'GET'}, 'tags': ['a', 'b'], 'long': 'x' * 200},
           'resource': {'attributes': {'host.name': 'h'}}, 'trace_id': 't'}
    line, kv, body, dropped = fa.render(src)
    assert line.startswith('b' * fa.MAX_BODY + '  [attributes: ') and body == 'b' * 700
    assert kv == {'event_name': 'ev', 'http.method': 'GET', 'long': 'x' * fa.MAX_VALUE, 'scope.name': 'sc',
                  'severity_text': 'INFO', 'tags': 'a, b'} and dropped == 0


def test_pick_keeps_newest_first_and_caps_at_n():
    rows = [fa.render({'body': {'text': f'line {i}'}}) for i in range(9)] + [fa.render({'body': {'text': 'line 0'}})]
    ex, bodies, _, _ = fa.pick(rows, n=4)
    assert bodies == ['line 0', 'line 1', 'line 2', 'line 3']


def test_write_json_leaves_the_old_file_on_failure(tmp_path):
    out = tmp_path / 'fx.json'; out.write_text('keep')
    with pytest.raises(TypeError):
        fa.write_json(str(out), {'x': {1, 2}})                    # a set cannot be written
    assert out.read_text() == 'keep'
    fa.write_json(str(out), [1])
    assert json.loads(out.read_text()) == [1]


def test_labelled_attribute_survives_the_key_cap():
    src = {'body': {'text': 'x'}, 'attributes': {**{f'a{i:02d}': i for i in range(25)}, 'user_id': 'u1'}}
    line, _, _, dropped = fa.render(src)
    assert 'user_id=' not in line and dropped == 6
    line, _, _, dropped = fa.render(src, first=fa.label_fields({'labels': {'sensitive': 'yes:attribute user_id'}}))
    assert 'user_id=u1' in line and dropped == 6


def test_idlike_values_do_not_count_as_different_inputs():
    rows = [fa.render({'body': {'text': 'ok'}, 'attributes': {'transactionId': str(i), 'cardType': 'visa'}}) for i in range(5)]
    ex, bodies, sigs, idlike = fa.pick(rows)
    assert len(ex) == 5 and bodies == ['ok'] * 5 and sigs == 1 and idlike == ['transactionId']
    rows += [fa.render({'body': {'text': 'ok'}, 'attributes': {'transactionId': 'z', 'cardType': 'amex'}})]
    assert fa.pick(rows)[2] == 2
    rows = [fa.render({'body': {'text': f'took {i}ms'}, 'attributes': {'cardType': 'visa'}}) for i in range(3)]
    assert fa.pick(rows)[2] == 3                                  # different bodies are different inputs


class StubES:
    """A live index answering searches from {phrase: [bodies, newest first]}. After every search, `ingest`
    {phrase: [bodies]} arrive at the front, as new records do on the lab cluster. A search on a point in time sees
    the index as it was when the point in time was opened; a search by `from` on the index sees it as it is now."""
    def __init__(self, by_phrase, ingest=None, fail_search=False, fail_close=False):
        self.by_phrase, self.ingest, self.fail_search, self.fail_close = by_phrase, ingest or {}, fail_search, fail_close
        self.calls, self.pits, self.closed = [], {}, []
    def searches(self): return [b for m, p, b in self.calls if p.endswith('_search')]
    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == 'DELETE':
            if self.fail_close:
                raise TimeoutError('close timed out')
            self.closed.append(body['id']); return {}
        if '/_pit' in path:
            pid = f'pit{len(self.pits)}'; self.pits[pid] = {k: list(v) for k, v in self.by_phrase.items()}
            return {'id': pid}
        if self.fail_search:
            raise OSError('search failed')
        f = body['query']['bool']['filter']
        ph = next((x['match_phrase']['body.text'] for x in f if 'match_phrase' in x), '')
        docs = (self.pits[body['pit']['id']] if 'pit' in body else self.by_phrase).get(ph, [])
        start = body['search_after'][0] + 1 if 'search_after' in body else body.get('from', 0)
        page = docs[start: start + body['size']]
        for p, new in self.ingest.items():
            self.by_phrase[p] = list(new) + self.by_phrase.get(p, [])
        return {'pit_id': body.get('pit', {}).get('id'), 'hits': {'total': {'value': len(docs)}, 'hits': [
            {'_source': d if isinstance(d, dict) else {'body': {'text': d}}, 'sort': [start + i]}
            for i, d in enumerate(page)]}}


def phrase_of(search):
    return next((x['match_phrase']['body.text'] for x in search['query']['bool']['filter'] if 'match_phrase' in x), '')


def test_collect_tries_the_next_phrase_when_one_finds_nothing():
    es = StubES({'logged in': ['hello there x user bob logged in']})
    rows, st = fa.collect(es, {'fingerprint': 'otel:svc:1', 'template': 'hello there <*> user <*> logged in'})
    assert [phrase_of(s) for s in es.searches()] == ['hello there', 'logged in'] and len(rows) == 1 and st['total'] == 1


def test_collect_tries_the_next_phrase_when_one_finds_only_other_templates():
    es = StubES({'request completed': ['request completed 5 path cart'] * 3,
                 'path checkout': ['request completed 7 path checkout']})
    rows, st = fa.collect(es, {'fingerprint': 'otel:svc:1', 'template': 'request completed <NUM> path checkout'})
    assert [phrase_of(s) for s in es.searches()] == ['request completed', 'path checkout']
    assert len(rows) == 1 and st['phrases_tried'] == 2
    assert [(t['total'], t['matched']) for t in st['tries']] == [(3, 0), (1, 1)]      # the one that found it too


def test_collect_pages_past_a_page_of_other_templates():
    docs = ['other kind'] * fa.PAGE + [f'user u{i} logged in' for i in range(10)]
    es = StubES({'logged in': docs})
    rows, st = fa.collect(es, {'fingerprint': 'otel:svc:1', 'template': 'user <*> logged in'})
    assert len(es.searches()) == 2 and st['scanned'] == fa.PAGE + 10 and st['matched'] == 10


def test_collect_does_not_repeat_records_while_the_index_ingests():
    docs = ['user bob logged in'] * (fa.PAGE + 10)                  # one distinct line: it pages to the end
    es = StubES({'logged in': docs}, ingest={'logged in': ['user bob logged in'] * 20})
    rows, st = fa.collect(es, {'fingerprint': 'otel:svc:1', 'template': 'user <*> logged in'})
    assert st['matched'] == fa.PAGE + 10 and st['scanned'] == fa.PAGE + 10    # paging by `from` gives PAGE + 30
    assert all('from' not in s for s in es.searches())


def test_collect_closes_its_point_in_time_even_on_failure():
    es = StubES({'logged in': ['user bob logged in']})
    fa.collect(es, {'fingerprint': 'otel:svc:1', 'template': 'user <*> logged in'})
    assert es.closed == list(es.pits)
    es = StubES({}, fail_search=True)
    with pytest.raises(OSError):
        fa.collect(es, {'fingerprint': 'otel:svc:1', 'template': 'user <*> logged in'})
    assert es.closed == list(es.pits) == ['pit0']


def test_check_uses_stored_bodies_and_flags_what_it_cannot_see():
    long_ok = 'user ' + 'b' * 700 + ' logged in'
    it = {'template': 'user <*> logged in',
          'examples': ['user bob logged in  [attributes: ]', 'user a b logged in  [attributes: ]',
                       long_ok[:fa.MAX_BODY] + '  [attributes: ]']}
    assert fa.check(it) == ['ok', 'fails', 'unchecked']
    it['example_bodies'] = ['user bob logged in', 'user a b logged in', long_ok]
    assert fa.check(it) == ['ok', 'fails', 'ok']
    unseen = {'fingerprint': 'otel:svc:3', 'template': 'user <*> logged in',
              'examples': [long_ok[:fa.MAX_BODY] + '  [attributes: ]']}        # only unchecked, no failure
    fx = [it, {'fingerprint': 'otel:svc:2', 'template': 'ok', 'examples': ['ok  [attributes: ]']}, unseen]
    it['fingerprint'] = 'otel:svc:1'
    assert list(rr.rows_to_refetch(fx)) == ['otel:svc:1', 'otel:svc:3']


def test_body_only_baseline_is_kept_on_rerun():
    it = {'examples': ['body line']}
    fa.apply(it, ['attrs v1'], ['b1'])
    fa.apply(it, ['attrs v2'], ['b2'])                           # second run on an attrs fixture
    assert it['examples_body_only'] == ['body line'] and it['examples'] == ['attrs v2'] and it['example_bodies'] == ['b2']
    fa.apply(it, [])
    assert it['examples'] == ['body line'] and it['examples_attrs_missing'] and 'example_bodies' not in it


def test_default_out_only_changes_the_extension():
    assert fa.default_out('/v/a.json.d/set.json') == '/v/a.json.d/set-attrs.json'


def test_existing_output_is_not_overwritten(tmp_path, monkeypatch):
    fx = tmp_path / 'x.json'; fx.write_text('[]')                # a run would succeed and overwrite
    monkeypatch.setattr(fa, 'FX', str(fx))
    monkeypatch.setattr(fa, 'load_es', lambda: StubES({}))       # no ES call is possible
    out = tmp_path / 'x-attrs.json'; out.write_text('keep')
    with pytest.raises(SystemExit):
        fa.main(['--out', str(out)])
    assert out.read_text() == 'keep'


def test_refetch_refuses_existing_outputs(tmp_path, monkeypatch):
    inp = tmp_path / 'v1.json'
    inp.write_text(json.dumps([{'fingerprint': 'otel:svc:1', 'template': 'user <*> logged in',
                                'examples': ['user a b logged in  [attributes: ]']}]))
    monkeypatch.setattr(fa, 'load_es', lambda: StubES({}))
    out = tmp_path / 'v2.json'; out.write_text('keep')
    with pytest.raises(SystemExit):
        rr.main([str(inp), str(out), str(tmp_path / 'sub.json')])
    assert out.read_text() == 'keep'


def test_refetch_relabels_before_choosing_rows(tmp_path, monkeypatch, capsys):
    """A row whose examples all match its template is still re-fetched when the new label names an attribute its
    examples do not show; rows the label change does not touch are kept as they are."""
    ok_line = 'user bob logged in  [attributes: a=1]'
    fx = [{'fingerprint': 'otel:svc:1', 'template': 'user <*> logged in', 'labels': {'sensitive': 'no'},
           'examples': [ok_line], 'example_bodies': ['user bob logged in']},
          {'fingerprint': 'otel:svc:2', 'template': 'ok', 'labels': {'sensitive': 'no'},
           'examples': ['ok  [attributes: a=1]'], 'example_bodies': ['ok']},
          {'fingerprint': 'syslog:h:1', 'template': 'x', 'labels': {}, 'examples': ['x']}]
    base = [dict(fx[0], labels={'sensitive': 'yes:attribute card.number'}, note='MA'), fx[1], fx[2]]
    inp, bp = tmp_path / 'v1.json', tmp_path / 'base.json'
    inp.write_text(json.dumps(fx)); bp.write_text(json.dumps(base))
    src = {'body': {'text': 'user bob logged in'}, 'attributes': {**{f'a{i:02d}': i for i in range(25)}, 'card': {'number': '4111'}}}
    es = StubES({'logged in': [src]})
    monkeypatch.setattr(fa, 'load_es', lambda: es)
    out, sub = tmp_path / 'v2.json', tmp_path / 'sub.json'
    assert list(rr.main([str(inp), str(out), str(sub), '--base', str(bp)])) == ['otel:svc:1']
    got, subset = json.loads(out.read_text()), json.loads(sub.read_text())
    assert [it['fingerprint'] for it in subset] == ['otel:svc:1']
    assert got[0]['labels'] == {'sensitive': 'yes:attribute card.number'} and got[0]['note'] == 'MA'
    assert 'card.number=4111' in got[0]['examples'][0] and rr.label_missing(got[0]) == []
    assert got[1]['examples'] == fx[1]['examples']


def test_a_failed_pit_close_neither_loses_rows_nor_hides_the_search_error(capsys):
    es = StubES({'logged in': ['user bob logged in']}, fail_close=True)
    rows, st = fa.collect(es, {'fingerprint': 'otel:svc:1', 'template': 'user <*> logged in'})
    assert len(rows) == 1 and 'PIT close failed' in capsys.readouterr().err
    es = StubES({}, fail_search=True, fail_close=True)
    with pytest.raises(OSError, match='search failed'):
        fa.collect(es, {'fingerprint': 'otel:svc:1', 'template': 'user <*> logged in'})


def test_collect_reports_every_phrase_it_tried():
    es = StubES({'request completed': ['request completed 5 path cart'] * 3})
    _, st = fa.collect(es, {'fingerprint': 'otel:svc:1', 'template': 'request completed <NUM> path checkout'})
    assert [(t['total'], t['matched']) for t in st['tries']] == [(3, 0), (0, 0), (0, 0)]


def test_label_names_resolve_loosely_as_the_labels_write_them():
    keys = ['app.email.recipient', '@OrderResult', 'card.number', 'card.type', 'scope.name']
    assert fa.resolve_label('email.recipient', keys) == ['app.email.recipient']     # namespace added
    assert fa.resolve_label('OrderResult', keys) == ['@OrderResult']                 # leading @
    assert fa.resolve_label('card', keys) == ['card.number', 'card.type']            # a nested object
    assert fa.resolve_label('card.number', keys + ['x.card.number']) == ['card.number']   # exact wins
    assert fa.resolve_label('recipient.email', keys) == [] and fa.resolve_label('Order', keys) == []
    src = {'body': {'text': 'x'}, 'attributes': {**{f'a{i:02d}': i for i in range(25)}, 'app': {'email': {'recipient': 'r'}}}}
    line, _, _, _ = fa.render(src, first=['email.recipient'])
    assert 'app.email.recipient=r' in line                                          # survives the key cap


def test_label_missing_reads_the_rendered_attributes():
    it = {'labels': {'sensitive': 'yes:attribute user.email'},
          'examples': ['a  [attributes: user.email=x; b=2]', 'a  [attributes: b=2; user.emailx=3]']}
    assert rr.label_missing(it) == ['user.email']
    it['examples'] = it['examples'][:1]
    assert rr.label_missing(it) == []
    assert rr.label_missing({'labels': {'sensitive': 'no'}, 'examples': ['a']}) == []
    loose = {'labels': {'sensitive': 'yes:attribute OrderResult'}, 'examples': ['a  [attributes: @OrderResult=x; b=2]']}
    assert rr.label_missing(loose) == []


def test_refetch_keeps_previous_examples_when_nothing_is_found(tmp_path, monkeypatch):
    fx = [{'fingerprint': 'otel:svc:1', 'template': 'user <*> logged in', 'labels': {},
           'examples': ['user a b logged in  [attributes: a=1]'], 'examples_body_only': ['body']}]
    inp = tmp_path / 'v1.json'; inp.write_text(json.dumps(fx))
    monkeypatch.setattr(fa, 'load_es', lambda: StubES({}))                    # the records have aged out
    out, sub = tmp_path / 'v2.json', tmp_path / 'sub.json'
    assert rr.main([str(inp), str(out), str(sub)]) == {}
    assert json.loads(out.read_text()) == fx                                   # previous examples kept
    assert json.loads(sub.read_text()) == []                                   # and not sent to the models again


def test_splice_replaces_only_the_rerun_rows():
    old = [{'fingerprint': f, 'run': r} for f in 'ab' for r in range(2)]
    new = [{'fingerprint': 'b', 'run': r, 'new': True} for r in range(2)]
    got = sa.splice(old, new)
    assert [r['fingerprint'] for r in got] == ['a', 'a', 'b', 'b'] and all(r.get('new') for r in got if r['fingerprint'] == 'b')
    with pytest.raises(ValueError):
        sa.splice(old, new[:1])


def test_splice_refuses_a_repeated_call_standing_in_for_a_missing_one():
    old = [{'fingerprint': 'b', 'draw': d, 'run': 0} for d in range(2)]
    with pytest.raises(ValueError, match="'b'"):
        sa.splice(old, [{'fingerprint': 'b', 'draw': 0, 'run': 0}] * 2)     # same count, wrong calls
    assert len(sa.splice(old, [dict(r, new=True) for r in old])) == 2


def test_splice_main_wants_three_paths_and_never_reads_the_process_argv(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, 'argv', ['splice_answers.py', 'a', 'b', str(tmp_path / 'never')])
    with pytest.raises(SystemExit):                                # reading sys.argv would open 'a' instead
        sa.main([])
    assert not (tmp_path / 'never').exists()
