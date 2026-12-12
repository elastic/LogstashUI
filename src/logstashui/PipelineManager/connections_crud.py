#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""HTTP views for connection CRUD, policy assignment, and pipeline listing."""

from django.http import JsonResponse, HttpResponse
from django.conf import settings
from django.template.loader import get_template
from django.templatetags.static import static
from django.utils.html import escape
from django.core.cache import cache
from django.db import transaction

from PipelineManager.models import Connection as ConnectionTable, Policy, Pipeline

from .forms import ConnectionForm

from Common.decorators import require_admin_role
from Common.elastic_utils import (
    IngestPipelineError,
    delete_ingest_pipeline,
    duplicate_ingest_pipeline,
    get_elastic_connection,
    rename_ingest_pipeline,
)

from . import manager_views
from .manager_views import (
    _logstash_yml_cpm_enabled,
    _normalize_status_blob_api_status,
    compute_policy_revision_state,
)

from datetime import datetime, timezone

from PipelineManager.agent_modes import is_embedded_connection
from PipelineManager.ingest_pipelines import build_groups, build_rows
from PipelineManager.agent_versions import (
    agent_version_relation as compute_version_relation,
    resolve_running_logstash_version,
)
from SNMP.models import Network

import logging

logger = logging.getLogger(__name__)

@require_admin_role
def GetConnectionsTable(request):
    """Return a paginated, filtered connections list for the main table.

    Query params:
        page: 1-based page number (default 1).
        page_size: 50 / 100 / 200 (default 50, max 200).
        search: Case-insensitive name match.
        policy: Policy id (int), or the string ``CENTRALIZED`` to show only
            Elasticsearch connections.
        state: ``online`` | ``offline`` | ``healthy`` | ``unhealthy`` |
            ``restarting``.

    Returns:
        JSON ``{connections, total, page, page_size, total_pages,
        has_next, has_previous, policies}``.  ``policies`` is a list of
        ``{id, name}`` dicts (used to populate the filter dropdown).

    Example:
        >>> # GET /ConnectionManager/GetConnectionsTable/?page=1&page_size=50
        >>> response.json()['total']
        142
    """
    try:
        page = max(1, int(request.GET.get('page', 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = min(max(1, int(request.GET.get('page_size', 50))), 200)
    except (TypeError, ValueError):
        page_size = 50

    search = request.GET.get('search', '').strip()
    policy_filter = request.GET.get('policy', '').strip()
    state_filter = request.GET.get('state', '').strip()

    # ── DB query ───────────────────────────────────────────────────────────────
    qs = ConnectionTable.objects.values(
        'connection_type', 'name', 'host', 'es_hosts', 'cloud_id', 'cloud_url', 'pk',
        'policy__name', 'policy_id', 'policy__policy_type', 'agent_id',
        'last_check_in', 'status_blob', 'desired_agent_version',
        'logstash_version_resolved', 'policy__current_revision_number',
    )
    if search:
        qs = qs.filter(name__icontains=search)
    if policy_filter == 'CENTRALIZED':
        qs = qs.filter(connection_type='CENTRALIZED')
    elif policy_filter:
        try:
            qs = qs.filter(policy_id=int(policy_filter))
        except (ValueError, TypeError):
            pass

    # Remove embedded connections (docker/auto) in Python
    all_conns = [c for c in qs if not is_embedded_connection(c)]

    # ── Sort: CENTRALIZED first, then by policy name, then by name ─────────────
    def _sort_key(conn):
        if conn['connection_type'] == 'CENTRALIZED':
            return (0, '', conn['name'] or '')
        return (1, conn['policy__name'] or '\xff', conn['name'] or '')

    all_conns.sort(key=_sort_key)

    # ── Enrich ─────────────────────────────────────────────────────────────────
    now = datetime.now(timezone.utc)
    for conn in all_conns:
        if conn['last_check_in']:
            conn['is_online'] = (now - conn['last_check_in']).total_seconds() < 600
        else:
            conn['is_online'] = False

        blob = conn.get('status_blob') if isinstance(conn.get('status_blob'), dict) else None
        _normalize_status_blob_api_status(blob)
        agent_ver = blob.get('agent_version') if blob else None
        conn['logstash_version'] = resolve_running_logstash_version(
            logstash_version_resolved=conn.get('logstash_version_resolved'),
            status_blob=blob,
        )
        conn['_agent_version_relation'] = compute_version_relation(
            agent_ver, settings.__PREFERRED_LS_AGENT_VERSION__
        )
        conn['_status'] = _compute_connection_status(conn)
        conn['_agent_version'] = agent_ver or ''

    # ── State filter (Python-level, status is computed) ────────────────────────
    if state_filter:
        if state_filter == 'online':
            all_conns = [c for c in all_conns if c['is_online']]
        elif state_filter == 'offline':
            all_conns = [c for c in all_conns if not c['is_online']]
        elif state_filter in ('healthy', 'unhealthy', 'restarting'):
            all_conns = [c for c in all_conns if c['_status'] == state_filter]

    # ── Feature badges ─────────────────────────────────────────────────────────
    policy_ids = {c['policy_id'] for c in all_conns if c.get('policy_id')}
    policy_cpm_map: dict = {}
    if policy_ids:
        for pid, yml in Policy.objects.filter(id__in=policy_ids).values_list('id', 'logstash_yml'):
            policy_cpm_map[pid] = _logstash_yml_cpm_enabled(yml)

    snmp_ids = set(Network.objects.values_list('connection_id', flat=True))
    snmp_ids.update(
        Network.objects.exclude(agent_connection_id__isnull=True)
        .values_list('agent_connection_id', flat=True)
    )
    snmp_ids.discard(None)

    for conn in all_conns:
        if conn['connection_type'] == 'CENTRALIZED':
            conn['_feature_cpm'] = True
            conn['_feature_agent'] = False
        else:
            conn['_feature_agent'] = True
            conn['_feature_cpm'] = policy_cpm_map.get(conn.get('policy_id'), False)
        conn['_feature_snmp'] = conn['pk'] in snmp_ids

    # ── Group colours ──────────────────────────────────────────────────────────
    _colors = ['blue', 'green', 'purple', 'pink', 'yellow', 'cyan']
    prev_group = None
    color_index = 0
    for i, conn in enumerate(all_conns):
        group = (
            f"CENTRALIZED_{conn['pk']}"
            if conn['connection_type'] == 'CENTRALIZED'
            else (conn['policy__name'] or 'no_policy')
        )
        if group != prev_group:
            conn['_group_color'] = _colors[color_index % len(_colors)]
            color_index += 1
        else:
            conn['_group_color'] = all_conns[i - 1]['_group_color']
        prev_group = group

    # ── Pagination ─────────────────────────────────────────────────────────────
    total = len(all_conns)
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, total_pages)
    offset = (page - 1) * page_size
    page_conns = all_conns[offset:offset + page_size]

    # ── Serialise ──────────────────────────────────────────────────────────────
    connections_out = []
    for conn in page_conns:
        connections_out.append({
            'pk': conn['pk'],
            'name': conn['name'],
            'connection_type': conn['connection_type'],
            'host': conn.get('host') or '',
            'es_hosts': (
                ConnectionTable(cloud_id=conn.get('cloud_id'), es_hosts=conn.get('es_hosts')).get_es_hosts()
                if conn['connection_type'] == 'CENTRALIZED' else []
            ),
            'cloud_id': conn.get('cloud_id') or '',
            'policy_id': conn.get('policy_id'),
            'policy_name': conn.get('policy__name') or '',
            'is_online': conn['is_online'],
            'status': conn['_status'],
            'agent_version': conn['_agent_version'],
            'desired_agent_version': conn.get('desired_agent_version') or '',
            'agent_version_relation': conn['_agent_version_relation'],
            'logstash_version': conn.get('logstash_version') or '',
            'feature_agent': conn['_feature_agent'],
            'feature_cpm': conn['_feature_cpm'],
            'feature_snmp': conn['_feature_snmp'],
            'group_color': conn['_group_color'],
            'last_check_in': conn['last_check_in'].isoformat() if conn.get('last_check_in') else None,
            'revision': (
                compute_policy_revision_state(
                    conn.get('status_blob'), conn.get('policy__current_revision_number')
                )
                if conn['connection_type'] != 'CENTRALIZED' else None
            ),
        })

    # Policy list for filter dropdown. Only exclude EMBEDDED: those connections
    # are hidden from the table entirely, so the policy would match nothing.
    # SIMULATE agents are real visible rows and must remain filterable.
    policies_out = list(
        Policy.objects
        .exclude(policy_type=Policy.PolicyType.EMBEDDED)
        .order_by('name')
        .values('id', 'name')
    )

    return JsonResponse({
        'connections': connections_out,
        'total': total,
        'page': page,
        'page_size': page_size,
        'total_pages': total_pages,
        'has_next': page < total_pages,
        'has_previous': page > 1,
        'policies': policies_out,
    })


def _form_error_text(form):
    """Return a form's errors as plain text, one ``Label: message`` per line.

    The connection modal shows these in toasts, which escape HTML, so the
    default ``<ul class="errorlist">`` rendering would show raw tags.

    Examples:
        >>> _form_error_text(form)  # doctest: +SKIP
        'Connection Name: This field is required.\\nAt least one Elasticsearch node URL is required ...'
    """
    lines = []
    for field, errors in form.errors.items():
        bound = form.fields.get(field)
        prefix = '' if field == '__all__' else f"{(bound.label if bound and bound.label else field)}: "
        lines.extend(f"{prefix}{error}" for error in errors)
    return "\n".join(lines)


def _compute_connection_status(conn):
    """Compute a displayable status string from a connection dict.

    Args:
        conn: Connection dict with ``is_online`` bool and optional ``status_blob``.

    Returns:
        One of ``'restarting'``, ``'offline'``, ``'unhealthy'``, ``'healthy'``.
    """
    blob = conn.get('status_blob') or {}
    if not isinstance(blob, dict):
        blob = {}
    logwatcher = blob.get('logwatcher') or {}
    if logwatcher.get('is_restarting'):
        return 'restarting'
    if not conn.get('is_online'):
        return 'offline'
    if blob:
        logstash_api = blob.get('logstash_api') or {}
        health_report = blob.get('health_report') or {}
        last_policy = blob.get('last_policy_apply') or {}
        if (
            blob.get('settings_path_found') is False
            or blob.get('logs_path_found') is False
            or blob.get('binary_path_found') is False
            or logstash_api.get('accessible') is False
            or logstash_api.get('status') == 'red'
            or last_policy.get('success') is False
            or health_report.get('status') in ('yellow', 'red')
        ):
            return 'unhealthy'
    return 'healthy'


def GetConnections(request):
    """Return all non-embedded connections for dropdown population.

    Returns:
        JSON array of ``{id, name, connection_type}``, or 500 on error.
    """
    try:
        from PipelineManager.agent_modes import is_embedded_connection

        connections = [
            {'id': conn['id'], 'name': conn['name'], 'connection_type': conn['connection_type']}
            for conn in ConnectionTable.objects.values(
                'id', 'name', 'connection_type', 'agent_id', 'policy__policy_type'
            )
            if not is_embedded_connection(conn)
        ]
        return JsonResponse(connections, safe=False, status=200)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


@require_admin_role
def AddConnection(request):
    """Create a connection from ``ConnectionForm`` POST and test connectivity.

    On a failed connectivity test the new row is deleted.

    Returns:
        JSON ``{success, connection_id?}``; 405 if not POST.
    """
    if request.method == "POST":

        form = ConnectionForm(request.POST)

        if form.is_valid():
            # Save the connection temporarily
            new_connection = form.save()

            # Test the connection
            success, message, warnings, reachable = manager_views.check_connectivity(new_connection.id)

            if not success:
                # If test fails, delete the connection and return JSON error
                new_connection.delete()
                logger.error(f"User '{request.user.username}' failed to add connection, {new_connection.id}")

                return JsonResponse({
                    'success': False,
                    'error': str(message),
                    'node_errors': warnings,
                }, status=200)

            # Connection test succeeded, return JSON response
            logger.info(f"User '{request.user.username}' added a new connection, {new_connection.id}")
            logger.info(f"Returning success response with connection ID: {new_connection.id}")
            return JsonResponse({
                'success': True,
                'connection_id': new_connection.id,
                'message': 'Connection created and tested successfully!',
                'warnings': warnings,
                'reachable': reachable,
            }, status=200)
        else:
            logger.warning(f"User '{request.user.username}' failed to add connection: {form.errors}")
            return JsonResponse({
                'success': False,
                'error': _form_error_text(form)
            }, status=200)

    return JsonResponse({'error': 'Invalid request method'}, status=405)


@require_admin_role
def DeleteConnection(request, connection_id=None):
    """Delete a connection and return an htmx toast + reload script.

    Args:
        connection_id: ``Connection`` primary key.
    """
    if request.method != "POST":
        return HttpResponse("Method not allowed", status=405)

    if not connection_id:
        return HttpResponse("Connection ID is required", status=400)

    connection = ConnectionTable.objects.filter(id=connection_id).first()
    if not connection:
        return HttpResponse(
            '<div class="p-4 mb-4 text-sm text-red-700 bg-red-100 rounded-lg">Connection not found</div>',
            status=404
        )

    connection_name = connection.name
    connection.delete()
    logger.warning(
        f"User '{request.user.username}' deleted connection '{connection_name}' (ID: {connection_id})")

    return JsonResponse({'success': True})


@require_admin_role
def GetConnection(request, connection_id):
    """Return CENTRALIZED connection details (no credentials) for the edit modal.

    Args:
        connection_id: ``Connection`` primary key.

    Returns:
        JSON with ``connection_mode``, ``cloud_id``, ``es_hosts``,
        ``kibana_url``, ``auth_type``, ``username``; 400 if not CENTRALIZED.
    """
    if request.method != "GET":
        return JsonResponse({'error': 'Invalid request method'}, status=405)

    connection = ConnectionTable.objects.filter(id=connection_id).first()
    if not connection:
        return JsonResponse({'success': False, 'error': 'Connection not found'}, status=404)

    if connection.connection_type != ConnectionTable.ConnectionType.CENTRALIZED:
        return JsonResponse({'success': False, 'error': 'Only centralized connections can be edited via this endpoint'}, status=400)

    auth_type = 'apiKey' if connection.api_key else 'basic'

    return JsonResponse({
        'success': True,
        'connection': {
            'id': connection.id,
            'name': connection.name,
            'connection_mode': 'cloud' if connection.cloud_id else 'url',
            'cloud_id': connection.cloud_id or '',
            'host': connection.host or '',
            'port': connection.port or '',
            'es_hosts': connection.get_es_hosts(),
            'kibana_url': connection.kibana_url or '',
            'auth_type': auth_type,
            'username': connection.username or '',
            'allow_self_signed_certs': connection.allow_self_signed_certs,
        }
    })


@require_admin_role
def UpdateConnection(request, connection_id):
    """Update an existing CENTRALIZED connection.

    Credentials must be re-supplied — they are tested before the change is
    committed. On connectivity test failure the database record is rolled
    back.

    Args:
        connection_id: ``Connection`` primary key.
    """
    if request.method != "POST":
        return JsonResponse({'error': 'Invalid request method'}, status=405)

    connection = ConnectionTable.objects.filter(id=connection_id).first()
    if not connection:
        return JsonResponse({'success': False, 'error': 'Connection not found'}, status=404)

    if connection.connection_type != ConnectionTable.ConnectionType.CENTRALIZED:
        return JsonResponse({'success': False, 'error': 'Only centralized connections can be edited'}, status=400)

    # Enforce credential re-entry
    auth_type = request.POST.get('auth_type', 'basic')
    if auth_type == 'basic':
        if not request.POST.get('password', '').strip():
            return JsonResponse({'success': False, 'error': 'Password is required when updating a connection'}, status=200)
    else:
        if not request.POST.get('api_key', '').strip():
            return JsonResponse({'success': False, 'error': 'API Key is required when updating a connection'}, status=200)

    # Clear the opposing credential on the instance before form binding so that
    # ConnectionForm.save()'s "keep existing if empty" logic doesn't silently
    # preserve a stale credential from the previous auth type.
    if auth_type == 'basic':
        connection.api_key = None
    else:
        connection.username = None
        connection.password = None

    form = ConnectionForm(request.POST, instance=connection)
    if not form.is_valid():
        logger.warning(f"User '{request.user.username}' submitted invalid update for connection {connection_id}: {form.errors}")
        return JsonResponse({'success': False, 'error': _form_error_text(form)}, status=200)

    test_success = False
    test_message = ""
    warnings = []
    reachable = []
    try:
        with transaction.atomic():
            updated_connection = form.save()
            test_success, test_message, warnings, reachable = manager_views.check_connectivity(updated_connection.id)
            if not test_success:
                transaction.set_rollback(True)
    except Exception as e:
        logger.error(f"User '{request.user.username}' encountered error updating connection {connection_id}: {e}")
        return JsonResponse({'success': False, 'error': str(e)}, status=200)

    if not test_success:
        logger.warning(f"User '{request.user.username}' failed connectivity test when updating connection {connection_id}")
        return JsonResponse({'success': False, 'error': str(test_message), 'node_errors': warnings}, status=200)

    logger.info(f"User '{request.user.username}' updated connection {connection_id}")
    return JsonResponse({
        'success': True,
        'connection_id': connection_id,
        'message': 'Connection updated and tested successfully!',
        'warnings': warnings,
        'reachable': reachable,
    }, status=200)


@require_admin_role
def UpgradeAgent(request, connection_id=None):
    """Set ``desired_agent_version`` so the agent upgrades on next check-in.

    Args:
        connection_id: Agent ``Connection`` primary key.
    """
    if request.method != "POST":
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)

    if not connection_id:
        return JsonResponse({'success': False, 'error': 'Connection ID is required'}, status=400)

    connection = ConnectionTable.objects.filter(id=connection_id).first()
    if not connection:
        return JsonResponse({'success': False, 'error': 'Connection not found'}, status=404)

    if connection.connection_type != 'AGENT':
        return JsonResponse({'success': False, 'error': 'Only agent connections can be upgraded'}, status=400)

    # Set desired version to the preferred version from settings
    connection.desired_agent_version = settings.__PREFERRED_LS_AGENT_VERSION__
    connection.save(update_fields=['desired_agent_version'])

    logger.info(
        f"User '{request.user.username}' requested upgrade for agent '{connection.name}' (ID: {connection_id}) "
        f"to version {settings.__PREFERRED_LS_AGENT_VERSION__}"
    )

    return JsonResponse({
        'success': True,
        'message': f'Agent will upgrade to v{settings.__PREFERRED_LS_AGENT_VERSION__} on next check-in'
    })

@require_admin_role
def change_connection_policy(request):
    """Assign a different policy to an agent connection.

    Args:
        connection_id: Agent connection pk.
        policy_id: Target policy pk.
    """
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Method not allowed"}, status=405)

    connection_id = request.POST.get('connection_id')
    policy_id = request.POST.get('policy_id')

    connection = ConnectionTable.objects.filter(
        id=connection_id, connection_type=ConnectionTable.ConnectionType.AGENT
    ).first()
    if not connection:
        return JsonResponse({"success": False, "error": "Agent connection not found"}, status=404)

    policy = Policy.objects.filter(id=policy_id).first()
    if not policy:
        return JsonResponse({"success": False, "error": "Policy not found"}, status=404)

    old_policy_name = connection.policy.name if connection.policy else "None"
    connection.policy = policy
    connection.save()
    logger.info(
        f"User '{request.user.username}' changed policy of connection '{connection.name}' "
        f"from '{old_policy_name}' to '{policy.name}'"
    )

    return JsonResponse({"success": True})


@require_admin_role
def restart_logstash(request):
    """Queue a Logstash restart for the next agent check-in.

    Args:
        connection_id: Agent connection pk.
    """
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Method not allowed"}, status=405)

    connection_id = request.POST.get('connection_id')

    connection = ConnectionTable.objects.filter(
        id=connection_id, connection_type=ConnectionTable.ConnectionType.AGENT
    ).first()
    if not connection:
        return JsonResponse({"success": False, "error": "Agent connection not found"}, status=404)

    connection.restart_on_next_checkin = True
    connection.save()
    logger.info(
        f"User '{request.user.username}' queued a Logstash restart for connection '{connection.name}' (ID: {connection_id})"
    )

    return JsonResponse({"success": True})


def GetPipelines(request, connection_id):
    """Render the collapsible pipeline list for one connection.

    CENTRALIZED rows are fetched from Elasticsearch; AGENT rows from the
    assigned policy (user pipelines plus this agent's SNMP pipelines).

    Args:
        connection_id: ``Connection`` primary key.
    """
    context = {}
    try:
        connection = ConnectionTable.objects.get(pk=connection_id)
    except ConnectionTable.DoesNotExist:
        return HttpResponse(
            '<div class="p-4 mb-4 text-sm text-red-700 bg-red-100 rounded-lg">Connection not found</div>',
            status=404
        )

    logstash_pipelines = []

    if connection.connection_type == "CENTRALIZED":
        # Fetch pipelines from Elasticsearch for centralized connections
        try:
            es = get_elastic_connection(connection.id)
            pipelines = es.logstash.get_pipeline()

            for pipeline_name, pipeline_data in pipelines.items():
                # Format last_modified timestamp
                last_modified_str = pipeline_data.get("last_modified", "")
                formatted_date = ""
                if last_modified_str:
                    try:
                        # Parse ISO 8601 format: 2025-11-23T05:30:52.421Z
                        dt = datetime.fromisoformat(last_modified_str.replace('Z', '+00:00'))
                        # Format as "Tuesday, January 14th 2025"
                        day = dt.day
                        suffix = 'th' if 11 <= day <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(day % 10, 'th')
                        formatted_date = dt.strftime(f'%A, %B {day}{suffix} %Y')
                    except Exception:
                        formatted_date = last_modified_str  # Fallback to original if parsing fails

                # Infer SNMP management for centralized pipelines from the
                # naming convention + [MANAGED] tag (no managed_by column in ES).
                description = pipeline_data.get("description", "")
                inferred_managed_by = (
                    'snmp'
                    if pipeline_name.startswith('snmp-') and '[MANAGED]' in description
                    else 'user'
                )

                logstash_pipelines.append(
                    {
                        "es_id": connection.id,
                        "es_name": connection.name,
                        "name": pipeline_name,
                        "description": description,
                        "last_modified": formatted_date,
                        "managed_by": inferred_managed_by,
                    }
                )

        except Exception as e:
            logger.exception("Couldn't connect to Elastic")

    else:  # AGENT connection type
        # Fetch pipelines from the associated policy for agent connections.
        #
        # An agent hosts (a) every user-authored pipeline on its base policy,
        # shared across all agents on that policy, plus (b) ONLY the SNMP
        # pipelines belonging to networks assigned to THIS specific agent.
        # SNMP pipelines for sibling agents on the same policy are excluded so
        # each agent sees exactly what it will actually run.
        if connection.policy:
            from django.db.models import Q
            from SNMP.snmp_crud import agent_snmp_pipeline_names

            own_snmp_names = agent_snmp_pipeline_names(connection)
            pipelines = Pipeline.objects.filter(policy=connection.policy).filter(
                Q(managed_by='user') | Q(managed_by='snmp', name__in=own_snmp_names)
            ).values(
                'id', 'name', 'description', 'last_updated', 'managed_by'
            )

            for p in pipelines:
                # Format last_updated timestamp
                formatted_date = ""
                if p['last_updated']:
                    try:
                        day = p['last_updated'].day
                        suffix = 'th' if 11 <= day <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(day % 10, 'th')
                        formatted_date = p['last_updated'].strftime(f'%A, %B {day}{suffix} %Y')
                    except Exception:
                        formatted_date = p['last_updated'].strftime('%Y-%m-%d %H:%M:%S')

                logstash_pipelines.append({
                    "es_id": connection.policy.id,  # Use policy ID for compatibility
                    "es_name": connection.name,
                    "name": p['name'],
                    "description": p['description'] or '',
                    "last_modified": formatted_date,
                    "policy_id": connection.policy.id,  # Add policy_id to each pipeline for delete/clone
                    "managed_by": p['managed_by'],
                })

    context['pipelines'] = logstash_pipelines
    context['es_id'] = connection.id
    context['policy_id'] = connection.policy.id if connection.policy else None
    context['editor_id_param'] = 'ls_id' if connection.policy else 'es_id'
    context['is_centralized'] = connection.connection_type == "CENTRALIZED"

    logstash_template = get_template("components/pipeline_manager/collapsible_row.html")
    html = logstash_template.render(context)
    return HttpResponse(html)


def GetIngestPipelines(request, connection_id):
    """Render the Elastic Ingest Pipelines tab for a CENTRALIZED connection.

    Pipelines are grouped into one card per integration, each with a tree of
    which pipelines call which.

    Args:
        connection_id: ``Connection`` primary key.

    Example:
        ``GET /ConnectionManager/GetIngestPipelines/3/`` returns a searchable
        card grid (e.g. one ``panw`` card holding all 16 PAN-OS pipelines).
    """
    connection = ConnectionTable.objects.filter(
        pk=connection_id, connection_type=ConnectionTable.ConnectionType.CENTRALIZED
    ).first()
    if not connection:
        return HttpResponse(
            '<div class="p-4 mb-4 text-sm text-red-700 bg-red-100 rounded-lg">Connection not found</div>',
            status=404
        )

    context = {'es_id': connection.id, 'groups': [], 'pipeline_count': 0, 'error': None}
    try:
        # Opening the tab always refetches, so it never shows a stale cache.
        index = _ingest_index(connection.id, refresh=True)
        context['groups'] = index['cards']
        context['pipeline_count'] = index['pipeline_count']
    except Exception as e:
        logger.exception(f"Couldn't fetch ingest pipelines for connection {connection_id}")
        context['error'] = str(e)

    html = get_template("components/pipeline_manager/ingest_pipeline_list.html").render(context)
    return HttpResponse(html)


INGEST_CACHE_SECONDS = 300


def _ingest_cache_key(connection_id):
    return f'ingest_pipelines:{connection_id}'


def _ingest_index(connection_id, refresh=False):
    """Return the grouped cards and list rows for a connection's ingest pipelines.

    Cached per connection for five minutes so expanding a card or switching to
    list mode doesn't refetch every pipeline. No ``CACHES`` backend is
    configured, so this is Django's per-process cache; a miss just refetches.

    Args:
        connection_id: ``Connection`` primary key.
        refresh: Refetch from Elasticsearch even when cached.

    Returns:
        dict: ``cards`` (:func:`build_groups`), ``rows`` (:func:`build_rows`)
        and ``pipeline_count``.

    Example:
        >>> _ingest_index(3)['pipeline_count']
        2229
    """
    key = _ingest_cache_key(connection_id)
    index = None if refresh else cache.get(key)
    if index is None:
        pipelines = dict(get_elastic_connection(connection_id).ingest.get_pipeline())
        index = {
            'cards': build_groups(pipelines),
            'rows': build_rows(pipelines),
            'pipeline_count': len(pipelines),
        }
        cache.set(key, index, INGEST_CACHE_SECONDS)
    return index


def _centralized_connection(connection_id):
    return ConnectionTable.objects.filter(
        pk=connection_id, connection_type=ConnectionTable.ConnectionType.CENTRALIZED
    ).first()


def _error_snippet(message, status):
    return HttpResponse(
        f'<div class="p-4 text-sm text-red-300 bg-red-900/30 border border-red-500/40 rounded-lg">{escape(message)}</div>',
        status=status,
    )


def GetIngestPipelineCard(request, connection_id):
    """Render one card's call tree, loaded when the card is first expanded.

    Args:
        connection_id: ``Connection`` primary key.
        card: Query parameter, the card ``title`` from :func:`build_groups`.

    Example:
        ``GET /ConnectionManager/GetIngestPipelineCard/3/?card=panw``
    """
    if not _centralized_connection(connection_id):
        return _error_snippet('Connection not found', 404)
    try:
        cards = _ingest_index(connection_id)['cards']
    except Exception as e:
        logger.exception(f"Couldn't fetch ingest pipelines for connection {connection_id}")
        return _error_snippet(f"Couldn't load ingest pipelines: {e}", 200)
    group = next((c for c in cards if c['title'] == request.GET.get('card')), None)
    if group is None:
        return _error_snippet('This group no longer exists. Reopen the tab to refresh.', 200)
    html = get_template("components/pipeline_manager/ingest_pipeline_card_detail.html").render(
        {'group': group, 'es_id': connection_id}
    )
    return HttpResponse(html)


def GetIngestPipelineList(request, connection_id):
    """Render list mode: a Kibana-style table of every ingest pipeline.

    Rows ship as JSON and the table is sorted, filtered and paged in the
    browser by ``ingest_pipelines.js``.

    Args:
        connection_id: ``Connection`` primary key.

    Example:
        ``GET /ConnectionManager/GetIngestPipelineList/3/``
    """
    if not _centralized_connection(connection_id):
        return _error_snippet('Connection not found', 404)
    try:
        rows = _ingest_index(connection_id)['rows']
    except Exception as e:
        logger.exception(f"Couldn't fetch ingest pipelines for connection {connection_id}")
        return _error_snippet(f"Couldn't load ingest pipelines: {e}", 200)
    rows = [{**row, 'icon': row['icon'] and static(row['icon'])} for row in rows]
    html = get_template("components/pipeline_manager/ingest_pipeline_list_table.html").render({
        'es_id': connection_id,
        'rows': rows,
        'rows_id': f'ingestRows-{connection_id}',
    })
    return HttpResponse(html)


def _ingest_action(request, connection_id, action):
    """Run a write action on one ingest pipeline and report it as JSON.

    Args:
        request: POST with ``pipeline`` (and ``new_name`` for rename).
        connection_id: ``Connection`` primary key.
        action: Callable ``(request) -> success message``.

    Returns:
        JsonResponse: ``{"success": true, "message": ...}`` or
        ``{"success": false, "error": ...}``.
    """
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    if not _centralized_connection(connection_id):
        return JsonResponse({'success': False, 'error': 'Connection not found'}, status=404)
    if not request.POST.get('pipeline'):
        return JsonResponse({'success': False, 'error': 'Pipeline name is required'}, status=400)
    try:
        message = action(request)
    except IngestPipelineError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)
    except Exception as e:
        logger.exception(f"Ingest pipeline action failed on connection {connection_id}")
        return JsonResponse({'success': False, 'error': str(e)}, status=500)
    finally:
        cache.delete(_ingest_cache_key(connection_id))
    logger.info(f"User '{request.user.username}': {message} (connection {connection_id})")
    return JsonResponse({'success': True, 'message': message})


@require_admin_role
def DuplicateIngestPipeline(request, connection_id):
    """Copy an ingest pipeline to ``"<name> (duplicate)"``.

    Example:
        ``POST /ConnectionManager/DuplicateIngestPipeline/3/`` with ``pipeline=logs-app``
    """
    def action(request):
        new_name = duplicate_ingest_pipeline(connection_id, request.POST['pipeline'])
        return f"Duplicated as '{new_name}'"
    return _ingest_action(request, connection_id, action)


@require_admin_role
def RenameIngestPipeline(request, connection_id):
    """Rename an ingest pipeline (copy to ``new_name``, then delete the original).

    Example:
        ``POST /ConnectionManager/RenameIngestPipeline/3/`` with ``pipeline=a&new_name=b``
    """
    def action(request):
        old_name, new_name = request.POST['pipeline'], request.POST.get('new_name', '').strip()
        rename_ingest_pipeline(connection_id, old_name, new_name)
        return f"Renamed '{old_name}' to '{new_name}'"
    return _ingest_action(request, connection_id, action)


@require_admin_role
def DeleteIngestPipeline(request, connection_id):
    """Delete an ingest pipeline.

    Example:
        ``POST /ConnectionManager/DeleteIngestPipeline/3/`` with ``pipeline=logs-app``
    """
    def action(request):
        delete_ingest_pipeline(connection_id, request.POST['pipeline'])
        return f"Deleted '{request.POST['pipeline']}'"
    return _ingest_action(request, connection_id, action)

@require_admin_role
def GetPolicyPipelines(request):
    """Return user-authored pipelines for a policy (JSON).

    Args:
        policy_id: Policy primary key.
    """
    policy_id = request.GET.get('policy_id')

    if not policy_id:
        return JsonResponse({'success': False, 'error': 'Policy ID is required'}, status=400)

    try:
        policy = Policy.objects.get(pk=policy_id)

        # The policy tab lists user-authored pipelines only. SNMP/managed
        # pipelines are surfaced per-agent on the Connections page, never here.
        pipelines = Pipeline.objects.filter(policy=policy, managed_by='user').values(
            'id', 'name', 'description', 'last_updated', 'managed_by'
        )

        pipelines_list = []
        for p in pipelines:
            pipelines_list.append({
                'id': p['id'],
                'name': p['name'],
                'description': p['description'] or '',
                'last_modified': p['last_updated'].strftime('%Y-%m-%d %H:%M:%S') if p['last_updated'] else 'N/A',
                'es_id': policy_id,  # Use policy_id as es_id for compatibility with frontend
                'policy_id': policy_id,  # Tells pipeline_list.js to use ls_id= in the editor URL
                'managed_by': p['managed_by'],
            })

        return JsonResponse({
            'success': True,
            'pipelines': pipelines_list
        })

    except Policy.DoesNotExist:
        return JsonResponse({'success': False, 'error': f'Policy with ID {policy_id} not found'}, status=404)
    except Exception as e:
        logger.error(f"Error fetching pipelines for policy {policy_id}: {e}")
        return JsonResponse({'success': False, 'error': str(e)}, status=500)

