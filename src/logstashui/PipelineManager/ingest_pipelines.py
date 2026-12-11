#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Group Elasticsearch ingest pipelines by integration and map how they call each other."""

import json
import re
from functools import cache
from pathlib import Path

INTEGRATIONS_FILE = Path(__file__).resolve().parent / 'data' / 'integrations.json'

FLEET_NAME = re.compile(r'^(?:logs|metrics|traces|synthetics|profiling)-(?P<package>[a-z0-9_]+)\.')
BEAT_NAME = re.compile(r'^(?P<beat>[a-z]+beat)-\d+\.\d+\.\d+-(?P<module>[a-z0-9_]+)-')
VERSION = re.compile(r'(?:^|-)(\d+\.\d+\.\d+)(?=-|$)')

BUILT_IN = 'Elastic built-in'
CUSTOM = 'Custom'


def group_key(name, body):
    """Return the card title a pipeline belongs to.

    Fleet's ``_meta.package.name`` wins, then the name patterns Fleet and Beats
    use, then a managed/unmanaged fallback.

    Args:
        name: Pipeline id.
        body: Pipeline definition from ``GET _ingest/pipeline``.

    Returns:
        str: Card title.

    Example:
        >>> group_key('logs-cisco_duo.auth-2.15.1', {})
        'cisco_duo'
        >>> group_key('filebeat-9.3.0-elasticsearch-gc-pipeline', {})
        'filebeat elasticsearch'
    """
    meta = body.get('_meta') or {}
    package = (meta.get('package') or {}).get('name')
    if package:
        return package
    if match := FLEET_NAME.match(name):
        return match['package']
    if match := BEAT_NAME.match(name):
        return f"{match['beat']} {match['module']}"
    return BUILT_IN if meta.get('managed') else CUSTOM


@cache
def _integrations():
    with open(INTEGRATIONS_FILE, encoding='utf-8') as f:
        return json.load(f)


def integration_display(key):
    """Return the label and bundled icon for a card.

    Icons ship in ``static/images/integrations/`` (refreshed by
    ``logstashui-tools/src/integration-icons``), so nothing is fetched at runtime.
    Beats cards borrow their module's icon, built-in pipelines use the
    Elasticsearch icon, and custom pipelines get none.

    Args:
        key: Card key from :func:`group_key`.

    Returns:
        tuple[str, str | None]: Display label and static path of the icon.

    Example:
        >>> integration_display('cisco_duo')
        ('Cisco Duo', 'images/integrations/cisco_duo.svg')
        >>> integration_display('filebeat elasticsearch')
        ('filebeat elasticsearch', 'images/integrations/elasticsearch.svg')
    """
    integrations = _integrations()
    if key == CUSTOM:
        return key, None
    icon_key = 'elasticsearch' if key == BUILT_IN else key.split(' ')[-1]
    icon = (integrations.get(icon_key) or {}).get('icon')
    label = (integrations.get(key) or {}).get('title', key)
    return label, icon and f'images/integrations/{icon}'


def pipeline_calls(processors):
    """Yield every ``pipeline`` processor reachable from a processor list.

    Descends into processor-level ``on_failure`` and ``foreach.processor``.

    Args:
        processors: A ``processors`` or ``on_failure`` list.

    Yields:
        tuple[str, bool]: Target pipeline name and its ``ignore_missing_pipeline`` flag.

    Example:
        >>> list(pipeline_calls([{'pipeline': {'name': 'a', 'ignore_missing_pipeline': True}}]))
        [('a', True)]
    """
    for processor in processors or []:
        for kind, config in processor.items():
            if not isinstance(config, dict):
                continue
            if kind == 'pipeline' and config.get('name'):
                yield config['name'], bool(config.get('ignore_missing_pipeline'))
            yield from pipeline_calls(config.get('on_failure'))
            if kind == 'foreach' and config.get('processor'):
                yield from pipeline_calls([config['processor']])


def pipeline_kind(body):
    """Classify a pipeline for the managed/deprecated filters.

    Args:
        body: Pipeline definition from ``GET _ingest/pipeline``.

    Returns:
        str: ``plain``, ``managed``, ``deprecated`` or ``managed-deprecated``.

    Example:
        >>> pipeline_kind({'deprecated': True, '_meta': {'managed': True}})
        'managed-deprecated'
    """
    flags = [
        name for name, on in (
            ('managed', (body.get('_meta') or {}).get('managed')),
            ('deprecated', body.get('deprecated')),
        ) if on
    ]
    return '-'.join(flags) or 'plain'


def build_groups(pipelines):
    """Build integration cards, each with a call tree of its pipelines.

    Args:
        pipelines: Response of ``GET _ingest/pipeline`` (name -> definition).

    Returns:
        list[dict]: Cards sorted by title, with the built-in and custom
        fallbacks last. Each card has ``title``, ``label`` and ``icon`` (see
        :func:`integration_display`), ``pipeline_count``,
        ``versions``, ``managed``,
        ``deprecated_count``, ``kinds`` (space-separated kinds of its entry
        pipelines, for the managed/deprecated filters), ``search_text`` and
        ``roots`` (tree nodes). A node has ``name``, ``exists``, ``optional``,
        ``cycle``, ``kind``, ``other_group`` (title when the target lives on
        another card), ``called_by`` (callers outside this card) and
        ``children``.

    Example:
        >>> cards = build_groups({
        ...     'logs-duo.auth-1.0.0': {'processors': [{'pipeline': {'name': 'logs-duo.auth-1.0.0-geo'}}]},
        ...     'logs-duo.auth-1.0.0-geo': {'processors': []},
        ... })
        >>> [c['title'] for c in cards], cards[0]['roots'][0]['children'][0]['name']
        (['duo'], 'logs-duo.auth-1.0.0-geo')
    """
    keys = {name: group_key(name, body) for name, body in pipelines.items()}
    calls = {}
    callers = {name: set() for name in pipelines}
    for name, body in pipelines.items():
        calls[name] = list(pipeline_calls(body.get('processors'))) + list(pipeline_calls(body.get('on_failure')))
        for target, _ in calls[name]:
            if target in callers:
                callers[target].add(name)

    def node(name, optional, path, key):
        body = pipelines.get(name)
        entry = {
            'name': name,
            'exists': body is not None,
            'optional': optional,
            'cycle': name in path,
            'kind': '',
            'other_group': None,
            'called_by': [],
            'children': [],
        }
        if body is None:
            return entry
        entry.update(
            description=body.get('description', ''),
            processor_count=len(body.get('processors', [])),
            managed=bool((body.get('_meta') or {}).get('managed')),
            deprecated=bool(body.get('deprecated')),
            kind=pipeline_kind(body),
        )
        if keys[name] != key:
            entry['other_group'] = keys[name]
            return entry
        entry['called_by'] = sorted(c for c in callers[name] if keys[c] != key)
        if entry['cycle']:
            return entry
        visited.add(name)
        entry['children'] = [node(t, opt, path | {name}, key) for t, opt in calls[name]]
        return entry

    members = {}
    for name, key in keys.items():
        members.setdefault(key, []).append(name)

    cards = []
    for key, names in members.items():
        names.sort()
        visited = set()
        roots = [node(n, False, frozenset(), key) for n in names if not any(keys[c] == key for c in callers[n])]
        # Pipelines that only appear inside an in-card cycle have no entry point.
        roots += [node(n, False, frozenset(), key) for n in names if n not in visited]
        label, icon = integration_display(key)
        cards.append({
            'title': key,
            'label': label,
            'icon': icon,
            'pipeline_count': len(names),
            'versions': sorted({m[1] for n in names if (m := VERSION.search(n))}, key=_version_sort),
            'managed': all((pipelines[n].get('_meta') or {}).get('managed') for n in names),
            'deprecated_count': sum(1 for n in names if pipelines[n].get('deprecated')),
            'kinds': ' '.join(sorted({root['kind'] for root in roots})),
            'search_text': ' '.join([key, label, *names, *(pipelines[n].get('description', '') for n in names)]).lower(),
            'roots': roots,
        })

    fallback = {BUILT_IN: 1, CUSTOM: 2}
    return sorted(cards, key=lambda c: (fallback.get(c['title'], 0), c['title'].lower()))


def _version_sort(version):
    return tuple(int(part) for part in version.split('.'))
