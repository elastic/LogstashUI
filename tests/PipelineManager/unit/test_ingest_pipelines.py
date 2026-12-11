#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

from pathlib import Path

from django.conf import settings

from PipelineManager.ingest_pipelines import (
    _integrations, build_groups, group_key, integration_display, pipeline_calls, pipeline_kind,
)


def card(cards, title):
    return next(c for c in cards if c['title'] == title)


class TestGroupKey:
    def test_fleet_package_meta_wins(self):
        assert group_key('synthetics-api-1.13.0', {'_meta': {'package': {'name': 'synthetics'}}}) == 'synthetics'

    def test_fleet_name_pattern(self):
        assert group_key('logs-cisco_duo.auth-2.15.1', {}) == 'cisco_duo'

    def test_beats_name_pattern(self):
        assert group_key('filebeat-9.3.0-elasticsearch-gc-pipeline', {}) == 'filebeat elasticsearch'

    def test_fallbacks(self):
        assert group_key('.fleet_final_pipeline-1', {'_meta': {'managed': True}}) == 'Elastic built-in'
        assert group_key('my-pipeline', {}) == 'Custom'


class TestIntegrationDisplay:
    def test_fleet_package_uses_registry_title_and_icon(self):
        assert integration_display('cisco_duo') == ('Cisco Duo', 'images/integrations/cisco_duo.svg')

    def test_beats_card_borrows_module_icon(self):
        assert integration_display('filebeat elasticsearch') == (
            'filebeat elasticsearch', 'images/integrations/elasticsearch.svg'
        )

    def test_fallbacks(self):
        assert integration_display('Elastic built-in') == ('Elastic built-in', 'images/integrations/elasticsearch.svg')
        assert integration_display('Custom') == ('Custom', None)
        assert integration_display('not_a_package') == ('not_a_package', None)

    def test_every_bundled_icon_exists(self):
        icon_dir = Path(settings.BASE_DIR) / 'PipelineManager' / 'static' / 'images' / 'integrations'
        missing = [e['icon'] for e in _integrations().values() if e['icon'] and not (icon_dir / e['icon']).is_file()]
        assert missing == []


class TestPipelineKind:
    def test_kinds(self):
        assert pipeline_kind({}) == 'plain'
        assert pipeline_kind({'_meta': {'managed': True}}) == 'managed'
        assert pipeline_kind({'deprecated': True}) == 'deprecated'
        assert pipeline_kind({'deprecated': True, '_meta': {'managed': True}}) == 'managed-deprecated'


class TestPipelineCalls:
    def test_finds_nested_references(self):
        processors = [
            {'pipeline': {'name': 'top'}},
            {'set': {'field': 'x', 'on_failure': [{'pipeline': {'name': 'in-on-failure'}}]}},
            {'foreach': {'field': 'list', 'processor': {'pipeline': {'name': 'in-foreach', 'ignore_missing_pipeline': True}}}},
        ]

        assert list(pipeline_calls(processors)) == [
            ('top', False), ('in-on-failure', False), ('in-foreach', True),
        ]


class TestBuildGroups:
    def test_entry_pipeline_with_children(self):
        cards = build_groups({
            'logs-duo.auth-1.0.0': {'processors': [
                {'pipeline': {'name': 'logs-duo.auth-1.0.0-geo'}},
                {'pipeline': {'name': 'logs-duo@custom', 'ignore_missing_pipeline': True}},
                {'pipeline': {'name': 'logs-duo.required'}},
            ]},
            'logs-duo.auth-1.0.0-geo': {'processors': []},
        })

        duo = card(cards, 'duo')
        assert duo['pipeline_count'] == 2
        assert duo['versions'] == ['1.0.0']
        [root] = duo['roots']
        geo, hook, required = root['children']
        assert geo['name'] == 'logs-duo.auth-1.0.0-geo' and geo['exists']
        assert not hook['exists'] and hook['optional']
        assert not required['exists'] and not required['optional']

    def test_reference_into_other_card_is_a_leaf_with_called_by(self):
        cards = build_groups({
            'logs-duo.auth-1.0.0': {'processors': [{'pipeline': {'name': 'shared'}}]},
            'shared': {'processors': [{'pipeline': {'name': 'shared-child'}}]},
            'shared-child': {'processors': []},
        })

        [root] = card(cards, 'duo')['roots']
        [shared] = root['children']
        assert shared['other_group'] == 'Custom' and shared['children'] == []
        custom_root = card(cards, 'Custom')['roots'][0]
        assert custom_root['name'] == 'shared'
        assert custom_root['called_by'] == ['logs-duo.auth-1.0.0']

    def test_cycle_is_marked_and_every_pipeline_appears(self):
        cards = build_groups({
            'a': {'processors': [{'pipeline': {'name': 'b'}}]},
            'b': {'processors': [{'pipeline': {'name': 'a'}}]},
        })

        [root] = card(cards, 'Custom')['roots']
        assert root['name'] == 'a'
        assert root['children'][0]['children'][0]['cycle']

    def test_kinds_for_filters(self):
        cards = build_groups({
            'logs-duo.auth-1.0.0': {
                '_meta': {'managed': True},
                'processors': [{'pipeline': {'name': 'logs-duo.old-1.0.0'}}],
            },
            'logs-duo.old-1.0.0': {'deprecated': True},
            'logs-duo.mine-1.0.0': {},
        })

        duo = card(cards, 'duo')
        assert duo['kinds'] == 'managed plain'
        assert duo['deprecated_count'] == 1
        auth = next(r for r in duo['roots'] if r['name'] == 'logs-duo.auth-1.0.0')
        assert auth['children'][0]['kind'] == 'deprecated'
        assert auth['children'][0]['deprecated']

    def test_fallback_cards_sort_last(self):
        cards = build_groups({
            'custom': {},
            '.built-in': {'_meta': {'managed': True}},
            'logs-zeta.x-1.0.0': {},
        })

        assert [c['title'] for c in cards] == ['zeta', 'Elastic built-in', 'Custom']
