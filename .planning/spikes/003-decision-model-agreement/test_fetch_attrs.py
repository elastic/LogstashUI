"""fetch_attrs: which records count as a fingerprint's examples, and how they are rendered. No ES calls."""
import os, sys
import pytest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_attrs as fa


def test_long_phrase_is_cut_at_a_word_boundary():
    words = ' '.join(f'word{i:03d}' for i in range(60))           # 479 chars, no masks
    p = fa.phrase(f'{words} <*>')
    assert 0 < len(p) <= fa.MAX_PHRASE
    assert words.startswith(p) and words[len(p)] == ' '            # ends on a whole word


def test_short_phrase_and_all_mask_template():
    assert fa.phrase('Charge request <NUM> received.') == 'Charge request'
    assert fa.phrase('<*> <*>') == ''
    assert fa.phrase('<NUM> %) | <NUM> ab <*>') == 'ab'            # punctuation-only runs have no terms


def test_mask_does_not_cross_tokens():
    rx = fa.tmpl_regex('user <*> logged in')
    assert rx.match('user bob logged in')
    assert not rx.match('user a b c logged in')                    # a different template
    assert not rx.match('user bob\nsays hi logged in')


def test_masks_inside_a_token_and_whitespace():
    rx = fa.tmpl_regex('took <NUM>ms id=<*> from <IP>')
    assert rx.match('  took 12ms id=abc   from 10.0.0.1 ')
    assert not rx.match('took 12 ms id=abc from 10.0.0.1')


def test_labelled_attribute_survives_the_key_cap():
    src = {'body': {'text': 'x'}, 'attributes': {**{f'a{i:02d}': i for i in range(25)}, 'user_id': 'u1'}}
    line, _, _, dropped = fa.render(src)
    assert 'user_id=' not in line and dropped == 6
    line, _, _, dropped = fa.render(src, first=fa.label_fields({'labels': {'sensitive': 'yes:attribute user_id'}}))
    assert 'user_id=u1' in line and dropped == 6


def test_idlike_values_do_not_count_as_different_inputs():
    rows = [fa.render({'body': {'text': 'ok'}, 'attributes': {'transactionId': str(i), 'cardType': 'visa'}}) for i in range(5)]
    ex, sigs, idlike = fa.pick(rows)
    assert len(ex) == 5 and sigs == 1 and idlike == ['transactionId']
    rows += [fa.render({'body': {'text': 'ok'}, 'attributes': {'transactionId': 'z', 'cardType': 'amex'}})]
    assert fa.pick(rows)[1] == 2
    rows = [fa.render({'body': {'text': f'took {i}ms'}, 'attributes': {'cardType': 'visa'}}) for i in range(3)]
    assert fa.pick(rows)[1] == 3                                  # different bodies are different inputs


def test_body_only_baseline_is_kept_on_rerun():
    it = {'examples': ['body line']}
    fa.apply(it, ['attrs v1'])
    fa.apply(it, ['attrs v2'])                                   # second run on an attrs fixture
    assert it['examples_body_only'] == ['body line'] and it['examples'] == ['attrs v2']
    fa.apply(it, [])
    assert it['examples'] == ['body line'] and it['examples_attrs_missing']


def test_default_out_only_changes_the_extension():
    assert fa.default_out('/v/a.json.d/set.json') == '/v/a.json.d/set-attrs.json'


def test_existing_output_is_not_overwritten(tmp_path, monkeypatch):
    fx = tmp_path / 'x.json'; fx.write_text('[]')                # a run would succeed and overwrite
    monkeypatch.setattr(fa, 'FX', str(fx))
    monkeypatch.setitem(sys.modules, 'es', type(sys)('es'))       # no ES call is possible
    out = tmp_path / 'x-attrs.json'; out.write_text('keep')
    with pytest.raises(SystemExit):
        fa.main(['--out', str(out)])
    assert out.read_text() == 'keep'
