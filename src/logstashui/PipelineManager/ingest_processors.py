#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Ingest processor catalog for the ingest pipeline editor's UI mode.

The catalog is generated from the Elasticsearch API specification
(``elastic/elasticsearch-specification``, ``output/schema/schema.json``) by
``manage.py sync_ingest_processors`` and stored in
``data/ingest_processors.json``. A hand-written overlay
(``data/ingest_processor_overlay.json``) adds what the specification can't
express: labels, picker categories, row summaries, and input overrides.
"""

import json
from datetime import datetime, timezone
from functools import cache
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / 'data'
CATALOG_PATH = DATA_DIR / 'ingest_processors.json'
OVERLAY_PATH = DATA_DIR / 'ingest_processor_overlay.json'
SPEC_URL = 'https://raw.githubusercontent.com/elastic/elasticsearch-specification/{branch}/output/schema/schema.json'

# Specification type names that get a dedicated input regardless of what they alias to.
NAMED_WIDGETS = {
    '_types.Field': 'field',
    '_types.Fields': 'fields',
    '_types.Script': 'painless',
    '_types.ScriptSource': 'painless',
}
NUMBER_TYPES = {'_builtins.number', '_types.integer', '_types.long', '_types.double', '_types.float'}


def _type_key(ref):
    return f"{ref['namespace']}.{ref['name']}"


def _widget(type_def, types):
    """Map a specification type to an editor input.

    Args:
        type_def: A property ``type`` node from ``schema.json``.
        types: Specification types keyed by ``namespace.name``.

    Returns:
        tuple[str, list | None]: Input kind and, for choices, the allowed values.
        Kinds: ``field``, ``fields``, ``text``, ``boolean``, ``number``,
        ``select``, ``multiselect``, ``list``, ``json``, ``value``, ``painless``,
        ``processors`` (nested list) and ``processor`` (one nested processor).

    Example:
        >>> _widget({'kind': 'instance_of', 'type': {'namespace': '_builtins', 'name': 'boolean'}}, {})
        ('boolean', None)
    """
    kind = type_def['kind']
    if kind == 'user_defined_value':
        return 'value', None
    if kind == 'dictionary_of':
        return 'json', None
    if kind == 'array_of':
        inner, options = _widget(type_def['value'], types)
        if inner in ('processor', 'processors'):
            return 'processors', None
        if inner == 'select':
            return 'multiselect', options
        return ('list', None) if inner in ('text', 'field', 'number') else ('json', None)
    if kind == 'union_of':
        inner = [_widget(item, types)[0] for item in type_def['items']]
        if set(inner) <= {'text', 'list', 'field', 'fields'}:
            return ('fields' if 'field' in inner or 'fields' in inner else 'list'), None
        if 'value' in inner:
            return 'value', None
        return 'text', None
    if kind != 'instance_of':
        return 'text', None

    key = _type_key(type_def['type'])
    if key in NAMED_WIDGETS:
        return NAMED_WIDGETS[key], None
    if key == 'ingest._types.ProcessorContainer':
        return 'processor', None
    if key == '_builtins.boolean':
        return 'boolean', None
    if key in NUMBER_TYPES:
        return 'number', None
    if key == '_builtins.string':
        return 'text', None
    target = types.get(key)
    if target is None:
        return 'text', None
    if target['kind'] == 'enum':
        return 'select', [member['name'] for member in target['members']]
    if target['kind'] == 'type_alias':
        return _widget(target['type'], types)
    return 'json', None


def _server_default(value):
    """Return a property's ``serverDefault`` as a plain value (the spec quotes strings)."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _fields(type_key, types):
    type_def = types[type_key]
    inherited = _fields(_type_key(type_def['inherits']['type']), types) if type_def.get('inherits') else []
    fields = []
    for prop in type_def.get('properties', []):
        widget, options = _widget(prop['type'], types)
        field = {
            'name': prop['name'],
            'widget': widget,
            'required': prop.get('required', False),
            'description': prop.get('description', ''),
        }
        if options:
            field['options'] = options
        if 'serverDefault' in prop:
            field['default'] = _server_default(prop['serverDefault'])
        if prop.get('deprecation'):
            field['deprecated'] = True
        fields.append(field)
    return inherited + fields


def build_catalog(schema, branch='main'):
    """Build the processor catalog from the specification's ``schema.json``.

    Fields shared by every processor (``ProcessorBase``) are listed once under
    ``common``; each processor lists only its own fields.

    Args:
        schema: Parsed ``output/schema/schema.json``.
        branch: Specification branch the schema came from, recorded as provenance.

    Returns:
        dict: ``source``, ``common`` (fields) and ``processors`` keyed by type,
        each with ``description``, ``doc_url`` and ``fields``.

    Example:
        >>> catalog = build_catalog(json.load(open('schema.json')))
        >>> [f['name'] for f in catalog['processors']['set']['fields']][:2]
        ['copy_from', 'field']
    """
    types = {_type_key(t['name']): t for t in schema['types']}
    common = [f for f in _fields('ingest._types.ProcessorBase', types) if f['name'] != 'on_failure']
    common_names = {f['name'] for f in common} | {'on_failure'}
    processors = {}
    for prop in types['ingest._types.ProcessorContainer']['properties']:
        own = [f for f in _fields(_type_key(prop['type']['type']), types) if f['name'] not in common_names]
        processors[prop['name']] = {
            'description': prop.get('description', ''),
            'doc_url': prop.get('docUrl', ''),
            'fields': own,
        }
        if prop.get('deprecation'):
            processors[prop['name']]['deprecated'] = True
    return {
        'source': {
            'repository': 'elastic/elasticsearch-specification',
            'branch': branch,
            'generated': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        },
        'common': common,
        'processors': dict(sorted(processors.items())),
    }


def _apply_overlay(catalog, overlay):
    """Merge the hand-written overlay into a generated catalog (returns a new dict).

    ``icon`` names a Logstash plugin image in ``static/images/``; most of those
    are the same generic filter image, which is also the default.
    """
    merged = json.loads(json.dumps(catalog))
    overrides = overlay.get('processors', {})
    for name, processor in merged['processors'].items():
        extra = overrides.get(name, {})
        processor['label'] = extra.get('label') or name.replace('_', ' ').capitalize()
        processor['category'] = extra.get('category', 'Other')
        processor['icon'] = extra.get('icon', 'mutate')
        if extra.get('summary'):
            processor['summary'] = extra['summary']
        for field in processor['fields']:
            field.update(extra.get('fields', {}).get(field['name'], {}))
    for field in merged['common']:
        field.update(overlay.get('common', {}).get(field['name'], {}))
    merged['categories'] = overlay.get('categories', [])
    return merged


@cache
def processor_catalog():
    """Return the generated catalog merged with the overlay, cached per process.

    Example:
        >>> processor_catalog()['processors']['grok']['label']
        'Grok'
    """
    catalog = json.loads(CATALOG_PATH.read_text(encoding='utf-8'))
    overlay = json.loads(OVERLAY_PATH.read_text(encoding='utf-8'))
    return _apply_overlay(catalog, overlay)
