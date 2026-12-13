#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

import json

from PipelineManager.ingest_processors import _apply_overlay, build_catalog, processor_catalog


def ref(namespace, name):
    return {'kind': 'instance_of', 'type': {'namespace': namespace, 'name': name}}


def prop(name, type_def, **extra):
    return {'name': name, 'type': type_def, 'required': extra.pop('required', False), **extra}


SCHEMA = {'types': [
    {'kind': 'type_alias', 'name': {'namespace': '_types', 'name': 'Field'}, 'type': ref('_builtins', 'string')},
    {'kind': 'enum', 'name': {'namespace': 'ingest._types', 'name': 'ConvertType'},
     'members': [{'name': 'integer'}, {'name': 'string'}]},
    {'kind': 'interface', 'name': {'namespace': 'ingest._types', 'name': 'ProcessorBase'}, 'properties': [
        prop('description', ref('_builtins', 'string')),
        prop('if', ref('_types', 'Script')),
        prop('on_failure', {'kind': 'array_of', 'value': ref('ingest._types', 'ProcessorContainer')}),
        prop('tag', ref('_builtins', 'string')),
    ]},
    {'kind': 'interface', 'name': {'namespace': 'ingest._types', 'name': 'ConvertProcessor'},
     'inherits': {'type': {'namespace': 'ingest._types', 'name': 'ProcessorBase'}}, 'properties': [
        prop('field', ref('_types', 'Field'), required=True, description='The field to convert.'),
        prop('ignore_missing', ref('_builtins', 'boolean'), serverDefault=False),
        prop('type', ref('ingest._types', 'ConvertType'), required=True),
        prop('media', ref('_builtins', 'string'), serverDefault='"application/json"'),
    ]},
    {'kind': 'interface', 'name': {'namespace': 'ingest._types', 'name': 'ForeachProcessor'},
     'inherits': {'type': {'namespace': 'ingest._types', 'name': 'ProcessorBase'}}, 'properties': [
        prop('processor', ref('ingest._types', 'ProcessorContainer'), required=True),
    ]},
    {'kind': 'interface', 'name': {'namespace': 'ingest._types', 'name': 'ProcessorContainer'}, 'properties': [
        prop('foreach', ref('ingest._types', 'ForeachProcessor'), docUrl='https://example/foreach'),
        prop('convert', ref('ingest._types', 'ConvertProcessor'), description='Converts a field.',
             docUrl='https://example/convert'),
    ]},
]}


class TestBuildCatalog:
    def test_common_fields_are_listed_once(self):
        catalog = build_catalog(SCHEMA, 'main')

        assert [f['name'] for f in catalog['common']] == ['description', 'if', 'tag']
        assert [f['name'] for f in catalog['processors']['convert']['fields']] == ['field', 'ignore_missing', 'type', 'media']
        assert catalog['source']['branch'] == 'main'

    def test_field_inputs_defaults_and_choices(self):
        fields = {f['name']: f for f in build_catalog(SCHEMA)['processors']['convert']['fields']}

        assert fields['field'] == {'name': 'field', 'widget': 'field', 'required': True, 'description': 'The field to convert.'}
        assert fields['ignore_missing']['default'] is False
        assert fields['type']['widget'] == 'select'
        assert fields['type']['options'] == ['integer', 'string']
        assert fields['media']['default'] == 'application/json'

    def test_nested_processor_and_doc_url(self):
        catalog = build_catalog(SCHEMA)

        assert catalog['processors']['foreach']['fields'][0]['widget'] == 'processor'
        assert catalog['processors']['convert']['doc_url'] == 'https://example/convert'
        assert list(catalog['processors']) == ['convert', 'foreach']


class TestOverlay:
    def test_labels_categories_and_field_overrides(self):
        overlay = {
            'categories': ['Transform'],
            'common': {'if': {'label': 'Condition'}},
            'processors': {'convert': {'label': 'Convert', 'category': 'Transform', 'summary': ['Converts "{field}"'],
                                       'fields': {'media': {'widget': 'select', 'options': ['a']}}}},
        }

        merged = _apply_overlay(build_catalog(SCHEMA), overlay)

        convert = merged['processors']['convert']
        assert (convert['label'], convert['category'], convert['summary']) == ('Convert', 'Transform', ['Converts "{field}"'])
        assert convert['fields'][3]['widget'] == 'select'
        assert merged['processors']['foreach']['label'] == 'Foreach'
        assert merged['processors']['foreach']['category'] == 'Other'
        assert merged['common'][1]['label'] == 'Condition'


class TestBundledCatalog:
    def test_every_processor_has_a_label_and_known_category(self):
        catalog = processor_catalog()

        assert len(catalog['processors']) >= 48
        for name, processor in catalog['processors'].items():
            assert processor['category'] in catalog['categories'], name
            assert processor['summary'], name

    def test_every_icon_exists(self):
        from PipelineManager.ingest_processors import DATA_DIR
        images = DATA_DIR.parent / 'static' / 'images'

        for name, processor in processor_catalog()['processors'].items():
            assert (images / f"{processor['icon']}.png").exists(), name

    def test_bundled_file_is_valid_json(self):
        from PipelineManager.ingest_processors import CATALOG_PATH
        assert json.loads(CATALOG_PATH.read_text())['processors']['set']['fields']
