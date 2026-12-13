#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""HTTP views for the visual/text pipeline editor and ES helpers."""

from django.shortcuts import render
from django.http import HttpResponse, JsonResponse, HttpResponseBadRequest
from django.conf import settings

from Common.decorators import require_admin_role
from Common.logstash_utils import get_logstash_pipeline
from Common.elastic_utils import get_elastic_connection, query_elasticsearch_documents, \
    get_elastic_connections_from_list, get_elasticsearch_indices, get_elasticsearch_field_mappings
from Common.validators import validate_pipeline_name
from Common import logstash_config_parse

from datetime import datetime, timezone
from html import escape

import json
import os
import logging
import traceback
import difflib

logger = logging.getLogger(__name__)


def _load_plugin_data():
    app_dir = os.path.dirname(os.path.abspath(__file__))
    json_path = os.path.join(app_dir, 'data', 'plugins.json')
    with open(json_path, 'r', encoding='utf-8') as f:
        data = json.load(f)
    return data


def _parse_queue_max_bytes(queue_max_bytes_str):
    """Parse a ``queue_max_bytes`` string like ``1gb`` into ``(value, unit)``.

    Args:
        queue_max_bytes_str: Size string from pipeline settings.

    Returns:
        ``(value, unit)``; defaults to ``(1, 'gb')``.
    """
    import re
    if not queue_max_bytes_str:
        return (1, 'gb')
    
    # Match number followed by optional unit (case insensitive)
    match = re.match(r'^(\d+(?:\.\d+)?)\s*([a-zA-Z]*)$', str(queue_max_bytes_str).strip())
    if match:
        value = match.group(1)
        unit = match.group(2).lower() if match.group(2) else 'gb'
        return (value, unit)
    
    # Default fallback
    return (1, 'gb')


def IngestPipelineEditor(request):
    """Render the editor for an Elasticsearch ingest pipeline (UI and Text modes).

    The pipeline's current definition is fetched from Elasticsearch. If it
    can't be loaded, the page shows why instead. A missing ``@custom``
    pipeline opens empty, and saving creates it.

    Args:
        es_id: CENTRALIZED connection pk.
        pipeline: Ingest pipeline id.

    Example:
        ``GET /ConnectionManager/IngestPipelines/Editor/?es_id=3&pipeline=logs-app``
    """
    from PipelineManager.models import Connection
    from Common.elastic_utils import get_ingest_pipeline

    connection = Connection.objects.filter(
        pk=request.GET.get('es_id') or None, connection_type=Connection.ConnectionType.CENTRALIZED
    ).first()
    pipeline = request.GET.get('pipeline', '')
    if connection is None or not pipeline:
        return HttpResponseBadRequest('A valid es_id and pipeline are required')

    from PipelineManager.ingest_processors import processor_catalog

    context = {
        'connection': connection, 'pipeline': pipeline, 'pipeline_json': None, 'error': None,
        'managed': False, 'catalog': processor_catalog(), 'is_new': False,
        'custom_pipeline': None,
    }
    try:
        definition = get_ingest_pipeline(connection.id, pipeline)
    except Exception as e:
        logger.exception(f"Couldn't load ingest pipeline '{pipeline}' from connection {connection.id}")
        context['error'] = f"Couldn't load this pipeline from Elasticsearch: {e}"
    else:
        if definition is None and pipeline.endswith('@custom'):
            # Managed pipelines call their @custom hooks with ignore_missing_pipeline, so most don't exist yet.
            context['pipeline_json'] = json.dumps({'processors': []}, indent=2)
            context['is_new'] = True
        elif definition is None:
            context['error'] = f"Ingest pipeline '{pipeline}' doesn't exist on {connection.name}."
        else:
            context['pipeline_json'] = json.dumps(definition, indent=2)
            context['managed'] = bool((definition.get('_meta') or {}).get('managed'))
            if context['managed']:
                context.update(_custom_pipeline_context(connection, definition))
    return render(request, 'ingest_pipeline_editor.html', context)


def _custom_pipeline_context(connection, definition):
    """Point a managed pipeline's editor at the ``@custom`` pipeline it calls.

    Fleet calls several (``global@custom`` … ``logs-ping_one.audit@custom``),
    broadest first; the last one is specific to this pipeline's dataset.

    Args:
        connection: CENTRALIZED ``Connection``.
        definition: The managed pipeline's definition.

    Returns:
        dict: ``custom_pipeline`` (``name``, ``url``, ``exists``, which is None
        when Elasticsearch couldn't say), or {} when it calls none.

    Example:
        >>> _custom_pipeline_context(conn, {'processors': [{'pipeline': {'name': 'logs@custom'}}]})['custom_pipeline']['name']
        'logs@custom'
    """
    from urllib.parse import urlencode
    from django.urls import reverse
    from Common.elastic_utils import get_ingest_pipeline
    from PipelineManager.ingest_pipelines import pipeline_calls

    names = list(dict.fromkeys(
        name for name, _ in pipeline_calls(definition.get('processors')) if name.endswith('@custom')
    ))
    if not names:
        return {}
    target = names[-1]
    try:
        exists = get_ingest_pipeline(connection.id, target) is not None
    except Exception:
        exists = None
    return {
        'custom_pipeline': {
            'name': target,
            'exists': exists,
            'url': f"{reverse('IngestPipelineEditor')}?{urlencode({'es_id': connection.id, 'pipeline': target})}",
        },
    }


def _ingest_request(request):
    """Return ``(connection, payload)`` for an ingest editor JSON POST, or ``(None, error response)``."""
    from PipelineManager.models import Connection

    if request.method != 'POST':
        return None, JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    try:
        payload = json.loads(request.body or b'{}')
    except ValueError:
        return None, JsonResponse({'success': False, 'error': 'Request body must be JSON'}, status=400)
    connection = Connection.objects.filter(
        pk=payload.get('es_id') or None, connection_type=Connection.ConnectionType.CENTRALIZED
    ).first()
    if connection is None:
        return None, JsonResponse({'success': False, 'error': 'Connection not found'}, status=404)
    if not isinstance(payload.get('pipeline'), dict):
        return None, JsonResponse({'success': False, 'error': 'pipeline must be a JSON object'}, status=400)
    return connection, payload


@require_admin_role
def SaveIngestPipeline(request):
    """Write an ingest pipeline from the editor (``PUT _ingest/pipeline/<name>``).

    Body (JSON): ``es_id``, ``name`` and ``pipeline`` (the definition).
    Timestamps Elasticsearch manages itself are dropped before writing.

    Example:
        ``POST /ConnectionManager/SaveIngestPipeline/`` with
        ``{"es_id": 3, "name": "logs-app", "pipeline": {"processors": []}}``
    """
    from Common.elastic_utils import create_ingest_pipeline, elasticsearch_error_message, writable_pipeline

    connection, payload = _ingest_request(request)
    if connection is None:
        return payload
    name = payload.get('name') or ''
    if not name:
        return JsonResponse({'success': False, 'error': 'Pipeline name is required'}, status=400)
    try:
        create_ingest_pipeline(connection.id, name, writable_pipeline(payload['pipeline']))
    except Exception as e:
        return JsonResponse({'success': False, 'error': elasticsearch_error_message(e)}, status=400)
    logger.info(f"User '{request.user.username}' saved ingest pipeline '{name}' on connection {connection.id}")
    return JsonResponse({'success': True, 'message': f"Saved '{name}'"})


def SimulateIngestPipeline(request):
    """Run the editor's current pipeline against test documents with per-processor results.

    Body (JSON): ``es_id``, ``pipeline`` and ``docs`` (Elasticsearch simulate documents).

    Example:
        ``POST /ConnectionManager/SimulateIngestPipeline/`` with
        ``{"es_id": 3, "pipeline": {...}, "docs": [{"_source": {"message": "hi"}}]}``
    """
    from Common.elastic_utils import elasticsearch_error_message, simulate_ingest_pipeline_verbose, writable_pipeline

    connection, payload = _ingest_request(request)
    if connection is None:
        return payload
    docs = payload.get('docs')
    if not isinstance(docs, list) or not docs:
        return JsonResponse({'success': False, 'error': 'Add at least one document'}, status=400)
    try:
        result = simulate_ingest_pipeline_verbose(connection.id, writable_pipeline(payload['pipeline']), docs)
    except Exception as e:
        return JsonResponse({'success': False, 'error': elasticsearch_error_message(e)}, status=400)
    return JsonResponse({'success': True, 'result': result})


def PipelineEditor(request):
    """Render the pipeline editor for an agent policy or ES pipeline.

    Args:
        ls_id or es_id: Policy pk or CENTRALIZED connection pk.
        pipeline: Pipeline name.
    """
    from django.conf import settings
    from PipelineManager.agent_modes import (
        list_simulation_targets,
        refresh_embedded_connection_async,
    )

    # Keep last_check_in fresh without blocking HTML on the live HTTP probe.
    refresh_embedded_connection_async()
    sim_targets = list_simulation_targets(ensure_embedded=True)
    selected_sim = request.session.get("sim_connection_id")
    if selected_sim is not None and not any(
        t["connection_id"] == selected_sim for t in sim_targets
    ):
        selected_sim = None
    if selected_sim is None and len(sim_targets) == 1:
        selected_sim = sim_targets[0]["connection_id"]
        request.session["sim_connection_id"] = selected_sim

    # Always warm a slot on page open/refresh when any sim target exists so
    # "Run simulate" is document-feed only (allocate is the slow path).
    has_simulate_agent = any(t.get("policy_type") == "SIMULATE" for t in sim_targets)
    sim_prealloc_on_load = bool(sim_targets)

    # Effective mode for modal/JS: prefer selected Sim target.
    # SIMULATE enrolled agents are host-side instances (not Docker embedded).
    selected_target = next(
        (t for t in sim_targets if t.get("connection_id") == selected_sim),
        None,
    )
    if selected_target:
        pt = (selected_target.get("policy_type") or "").upper()
        if pt == "SIMULATE":
            effective_sim_mode = "simulate"
        elif pt == "EMBEDDED":
            effective_sim_mode = "embedded"
        else:
            effective_sim_mode = "embedded"
    elif has_simulate_agent:
        effective_sim_mode = "simulate"
    else:
        effective_sim_mode = "embedded"

    context = {
        "plugin_data": _load_plugin_data(),
        "simulation_mode": effective_sim_mode,
        "sim_targets": sim_targets,
        "selected_sim_connection_id": selected_sim,
        "sim_prealloc_on_load": sim_prealloc_on_load,
    }

    if request.method == "GET":
        ls_id = request.GET.get("ls_id")
        es_id = request.GET.get("es_id")
        pipeline_name = request.GET.get("pipeline")

        # Validate required parameters
        if not (ls_id or es_id) or not pipeline_name:
            return HttpResponseBadRequest("Missing required parameters: (es_id or ls_id) and pipeline")

        if ls_id:
            from PipelineManager.models import Pipeline as PipelineModel
            try:
                pipeline_obj = PipelineModel.objects.get(policy_id=ls_id, name=pipeline_name)
            except PipelineModel.DoesNotExist:
                return HttpResponseBadRequest(f"Could not find pipeline '{pipeline_name}' in policy {ls_id}")
            pipeline_config = {
                'pipeline': pipeline_obj.lscl,
                'pipeline_settings': {
                    'pipeline.workers': pipeline_obj.pipeline_workers,
                    'pipeline.batch.size': pipeline_obj.pipeline_batch_size,
                    'pipeline.batch.delay': pipeline_obj.pipeline_batch_delay,
                    'queue.type': pipeline_obj.queue_type,
                    'queue.max_bytes': pipeline_obj.queue_max_bytes,
                    'queue.checkpoint.writes': pipeline_obj.queue_checkpoint_writes,
                },
                'description': pipeline_obj.description or '',
            }
            context['ls_id'] = ls_id
            context['policy_name'] = pipeline_obj.policy.name
            from PipelineManager.models import Keystore
            context['keystore_keys'] = list(
                Keystore.objects.filter(policy_id=ls_id).values_list('key_name', flat=True)
            )
        else:
            context['es_id'] = es_id
            from PipelineManager.models import Connection as ConnectionModel
            try:
                connection_obj = ConnectionModel.objects.get(pk=es_id)
                context['connection_name'] = connection_obj.name
            except ConnectionModel.DoesNotExist:
                pass
            pipeline_config = get_logstash_pipeline(es_id, pipeline_name)
            if not pipeline_config:
                return HttpResponseBadRequest(f"Could not fetch pipeline '{pipeline_name}' from connection {es_id}")

        context['pipeline_text'] = pipeline_config['pipeline']

        # Flatten pipeline settings with defaults for template access
        settings = pipeline_config.get('pipeline_settings', {})
        
        # Parse queue_max_bytes into value and unit
        queue_max_bytes_str = settings.get('queue.max_bytes', '1gb')
        queue_value, queue_unit = _parse_queue_max_bytes(queue_max_bytes_str)
        
        context['pipeline_settings'] = {
            'description': pipeline_config.get('description', ''),
            'pipeline_workers': settings.get('pipeline.workers', 1),
            'pipeline_batch_size': settings.get('pipeline.batch.size', 128),
            'pipeline_batch_delay': settings.get('pipeline.batch.delay', 50),
            'queue_type': settings.get('queue.type', 'memory'),
            'queue_max_bytes': queue_max_bytes_str,
            'queue_max_bytes_value': queue_value,
            'queue_max_bytes_unit': queue_unit,
            'queue_checkpoint_writes': settings.get('queue.checkpoint.writes', 1024),
        }
        context['pipeline_name'] = pipeline_name
        context['parsing_error'] = None

        try:
            parsed_config = logstash_config_parse.logstash_config_to_components(context['pipeline_text'])
            # logstash_config_to_components returns a JSON string, so parse it back to a dict
            context['component_data'] = json.loads(parsed_config)
        except Exception as e:
            # Capture the parsing error to show to the user
            context['parsing_error'] = str(e)
            context['component_data'] = {
                "input": [],
                "filter": [],
                "output": []
            }

    return render(request, "pipeline_editor.html", context=context)


def GetCurrentPipelineCode(request, components={}):
    """Render generated LSCL as an HTML ``<pre>`` block.

    Args:
        components: Optional components dict; otherwise read from POST
            ``components``.
    """
    if not components:
        data = json.loads(request.POST.get("components"))
    else:
        data = components
    parser = logstash_config_parse.ComponentToPipeline(data)
    config = parser.components_to_logstash_config()

    # Return the code wrapped in a pre tag with proper formatting
    return HttpResponse(
        f'<pre class="bg-gray-900 text-green-400 p-4 rounded overflow-auto"><code class="language-ruby">{escape(config)}</code></pre>',
        content_type="text/html"
    )


@require_admin_role
def SavePipeline(request):
    """Save LSCL from text mode or generated from visual components.

    Args:
        pipeline: Pipeline name.
        ls_id or es_id: Policy pk or CENTRALIZED connection pk.
        pipeline_config or components: Raw LSCL or components JSON.
    """
    if "save_pipeline" in request.POST:
        pipeline_name = request.POST.get("pipeline")

        # Validate pipeline name
        is_valid, error_msg = validate_pipeline_name(pipeline_name)
        if not is_valid:
            return HttpResponse(
                f'<div class="p-4 bg-red-900/20 border border-red-600 rounded-lg"><p class="text-red-400">{error_msg}</p></div>',
                status=400
            )

        # Check if we have raw pipeline config (from Text mode) or components (from UI mode)
        pipeline_config = request.POST.get("pipeline_config")

        if pipeline_config:
            # Use the raw pipeline config directly from Text mode
            config = pipeline_config
            logger.info(f"Saving pipeline from Text mode (raw config)")
        else:
            # Generate config from components (UI mode)
            components_json = request.POST.get("components")
            if not components_json:
                return HttpResponse(
                    f'<div class="p-4 bg-red-900/20 border border-red-600 rounded-lg"><p class="text-red-400">Missing pipeline configuration</p></div>',
                    status=400
                )

            data = json.loads(components_json)
            add_ids = request.POST.get("add_ids", "false").lower() == "true"
            parser = logstash_config_parse.ComponentToPipeline(data, add_ids=add_ids)
            config = parser.components_to_logstash_config()

            # Validate that the generated config can be converted back to components
            try:
                logstash_config_parse.logstash_config_to_components(config)
            except Exception as e:
                # If conversion fails, return detailed error to user
                error_message = escape(str(e))
                return HttpResponse(
                    f"""<div class="p-4 bg-red-900/20 border border-red-600 rounded-lg">
                        <h3 class="text-lg font-semibold text-red-400 mb-2">We're sorry! Something went wrong in the conversion of your pipeline!</h3>
                        <div class="bg-gray-900 p-4 rounded mt-2 text-sm text-gray-300 font-mono whitespace-pre-wrap overflow-auto max-h-96">
{error_message}
                        </div>
                        <p class="mt-4 text-gray-300">Please report this issue to us so we can fix it!!</p>
                    </div>""",
                    status=400
                )

        ls_id = request.POST.get("ls_id") or None
        if ls_id == "null": ls_id = None

        if ls_id:
            from PipelineManager.models import Pipeline as PipelineModel, Policy
            policy = Policy.objects.get(pk=ls_id)
            pipeline_obj = PipelineModel.objects.get(policy=policy, name=pipeline_name)
            pipeline_obj.lscl = config
            pipeline_obj.save()  # triggers pipeline_hash recomputation via model save() override
            policy.has_undeployed_changes = True
            policy.save(update_fields=['has_undeployed_changes'])
            logger.info(f"User '{request.user.username}' saved pipeline '{pipeline_name}' to policy {ls_id}")
            return HttpResponse("Pipeline saved successfully!")

        es = get_elastic_connection(request.POST.get("es_id"))
        current_pipeline_config = es.logstash.get_pipeline(id=pipeline_name)

        pipeline_data = current_pipeline_config.get(pipeline_name, {})

        es.logstash.put_pipeline(id=pipeline_name, body={
            "pipeline": config,
            "last_modified": datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z',
            "pipeline_metadata": pipeline_data.get('pipeline_metadata', {"version": 1, "type": "logstash_pipeline"}),
            "username": "logstashui",
            "pipeline_settings": pipeline_data.get('pipeline_settings', {}),
            "description": pipeline_data.get('description', '')
        }
                                 )

        logger.info(
            f"User '{request.user.username}' saved pipeline '{pipeline_name}' (Connection ID: {request.POST.get('es_id')})")
        return HttpResponse("Pipeline saved successfully!")

    return HttpResponse("Invalid request", status=400)


def ComponentsToConfig(request):
    """Convert visual-editor components JSON to Logstash configuration text.

    Args:
        components: Components JSON string.
    """
    if request.method == "POST":
        try:
            components_json = request.POST.get("components")
            if not components_json:
                return HttpResponse("No components provided", status=400)

            # Parse components
            components = json.loads(components_json)

            # Convert to config using the same logic as SavePipeline
            parser = logstash_config_parse.ComponentToPipeline(components, add_ids=False)
            config = parser.components_to_logstash_config()

            # Return plain text config
            return HttpResponse(config, content_type="text/plain")
        except Exception as e:
            logger.error(f"Error converting components to config: {str(e)}")
            return HttpResponse(f"Error: {str(e)}", status=500)

    return HttpResponse("Method not allowed", status=405)


def ConfigToComponents(request):
    """Convert Logstash configuration text to visual-editor components JSON.

    Args:
        config_text: LSCL string.
    """
    if request.method == "POST":
        try:
            config_text = request.POST.get("config_text")
            if not config_text:
                return JsonResponse({"error": "No config text provided"}, status=400)

            # Parse config text to components
            components = logstash_config_parse.logstash_config_to_components(config_text)

            # Return components as JSON with safe=False to allow nested structures
            return JsonResponse(components, safe=False)
        except Exception as e:
            logger.error(f"Error converting config to components: {str(e)}")
            return JsonResponse({"error": str(e)}, status=500)

    return JsonResponse({"error": "Method not allowed"}, status=405)


def GetDiff(request):
    """Generate a unified diff between saved and in-progress pipeline configs.

    Args:
        ls_id or es_id: Policy pk or CENTRALIZED connection pk.
        pipeline: Pipeline name.
        pipeline_text or components: New config (text or visual).
    """
    if request.method == "POST":
        ls_id = request.POST.get("ls_id") or None
        if ls_id == "null": ls_id = None
        es_id = request.POST.get("es_id") or None
        if es_id == "null": es_id = None
        pipeline_name = request.POST.get("pipeline")
        pipeline_text = request.POST.get("pipeline_text")  # Raw text from Text mode
        components_json = request.POST.get("components")
        add_ids = request.POST.get("add_ids", "false").lower() == "true"

        # Need either pipeline_text or components, and either ls_id or es_id
        if not (ls_id or es_id) or not pipeline_name or (not pipeline_text and not components_json):
            return JsonResponse({"error": "Missing required parameters"}, status=400)

        try:
            # Get the current pipeline — from DB for ls_id, or from Elasticsearch for es_id
            if ls_id:
                from PipelineManager.models import Pipeline as PipelineModel
                try:
                    current_pipeline = PipelineModel.objects.get(policy_id=ls_id, name=pipeline_name).lscl
                except PipelineModel.DoesNotExist:
                    return JsonResponse({"error": f"Pipeline '{pipeline_name}' not found in policy {ls_id}"}, status=404)
            else:
                current_pipeline = get_logstash_pipeline(es_id, pipeline_name)['pipeline']

            # Generate the new pipeline - either from raw text or from components
            if pipeline_text:
                # Use the raw text directly from Text mode
                new_pipeline = pipeline_text
            else:
                # Generate from components (UI mode)
                components = json.loads(components_json)
                parser = logstash_config_parse.ComponentToPipeline(components, add_ids=add_ids)
                new_pipeline = parser.components_to_logstash_config()

            # Generate unified diff
            diff = difflib.unified_diff(
                current_pipeline.splitlines(keepends=True),
                new_pipeline.splitlines(keepends=True),
                fromfile='Current Pipeline',
                tofile='New Pipeline (After Save)',
                lineterm=''
            )

            # Convert to string
            diff_text = ''.join(diff)

            # Calculate stats
            current_lines = len(current_pipeline.splitlines())
            new_lines = len(new_pipeline.splitlines())
            line_diff = new_lines - current_lines
            diff_sign = '+' if line_diff > 0 else ''
            stats = f"Current: {current_lines} lines | New: {new_lines} lines ({diff_sign}{line_diff})"

            return JsonResponse({
                'diff': diff_text,
                'stats': stats,
                'current': current_pipeline,
                'new': new_pipeline
            })

        except Exception as e:
            logger.error(f"Error generating diff: {str(e)}")
            return JsonResponse({"error": f"Error generating diff: {str(e)}"}, status=500)

    return JsonResponse({"error": "Method not allowed"}, status=405)


def GetElasticsearchConnections(request):
    """Return CENTRALIZED Elasticsearch connections for simulation input."""
    try:
        # Use existing function that returns connections with ES clients
        connections_list = get_elastic_connections_from_list()

        # Format for dropdown: extract id and name
        connections = [{'id': conn['id'], 'name': conn['name']} for conn in connections_list]

        return JsonResponse({"connections": connections})
    except Exception as e:
        logger.error(f"Error fetching Elasticsearch connections: {e}")
        return JsonResponse({"error": str(e)}, status=500)


def GetElasticsearchIndices(request):
    """Return Elasticsearch index names matching a typeahead pattern.

    Args:
        connection_id: CENTRALIZED connection pk.
        pattern: Index pattern (default ``*``).
    """

    connection_id = request.GET.get("connection_id")
    pattern = request.GET.get("pattern", "*")

    if not connection_id:
        return JsonResponse({"error": "connection_id is required"}, status=400)

    try:
        indices = get_elasticsearch_indices(connection_id, pattern)
        return JsonResponse({"indices": indices})
    except Exception as e:
        logger.error(f"Error fetching Elasticsearch indices: {e}")
        return JsonResponse({"error": str(e)}, status=500)


def GetElasticsearchFields(request):
    """Return field mappings from an Elasticsearch index.

    Args:
        connection_id: CENTRALIZED connection pk.
        index: Index name.
    """

    connection_id = request.GET.get("connection_id")
    index = request.GET.get("index")

    if not connection_id or not index:
        return JsonResponse({"error": "connection_id and index are required"}, status=400)

    try:
        fields = get_elasticsearch_field_mappings(connection_id, index)
        return JsonResponse({"fields": fields})
    except Exception as e:
        logger.error(f"Error fetching Elasticsearch fields: {e}")
        return JsonResponse({"error": str(e)}, status=500)


def QueryElasticsearchDocuments(request):
    """Query Elasticsearch documents to feed a simulation.

    Args:
        connection_id: CENTRALIZED connection pk.
        index: Index name.
        query_method: ``field``, ``docid``, or ``entire``.
        field, size, query, doc_ids: Method-specific parameters.
    """

    connection_id = request.POST.get("connection_id")
    index = request.POST.get("index")
    query_method = request.POST.get("query_method")  # 'field' or 'docid'

    if not connection_id or not index:
        return JsonResponse({"error": "connection_id and index are required"}, status=400)

    try:
        if query_method == "docid":
            doc_ids = request.POST.get("doc_ids", "").strip().split("\n")
            doc_ids = [d.strip() for d in doc_ids if d.strip()]
            documents = query_elasticsearch_documents(connection_id, index, doc_ids=doc_ids)
        elif query_method == "entire":
            # Entire document - fetch with all fields
            size = int(request.POST.get("size", 10))
            query = request.POST.get("query", "")
            documents = query_elasticsearch_documents(
                connection_id, index, field=None, size=size, query_string=query
            )
        else:  # field method
            field = request.POST.get("field")
            size = int(request.POST.get("size", 10))
            query = request.POST.get("query", "")

            if not field:
                return JsonResponse({"error": "field is required for field-based queries"}, status=400)

            documents = query_elasticsearch_documents(
                connection_id, index, field=field, size=size, query_string=query
            )

        return JsonResponse({"documents": documents})
    except Exception as e:
        logger.error(f"Error querying Elasticsearch documents: {e}")
        return JsonResponse({"error": str(e)}, status=500)


def GetPluginDocumentation(request):
    """Return an allowlisted plugin documentation URL for the editor iframe.

    Args:
        type: Plugin type (input/filter/output).
        name: Plugin name.
    """
    plugin_type = request.GET.get("type")
    plugin_name = request.GET.get("name")
    
    if not plugin_type or not plugin_name:
        return JsonResponse({"error": "type and name are required"}, status=400)
    
    try:
        # Load plugin data to get the documentation URL
        plugin_data = _load_plugin_data()
        
        if plugin_type not in plugin_data:
            return JsonResponse({"error": f"Invalid plugin type: {plugin_type}"}, status=400)
        
        if plugin_name not in plugin_data[plugin_type]:
            return JsonResponse({"error": f"Plugin not found: {plugin_name}"}, status=404)
        
        plugin = plugin_data[plugin_type][plugin_name]
        doc_url = plugin.get("link")
        
        if not doc_url:
            return JsonResponse({"error": "No documentation URL available for this plugin"}, status=404)
        
        # Allowlist of trusted documentation domains
        ALLOWED_DOC_DOMAINS = [
            "www.elastic.co",
            "elastic.co",
            "github.com",
            "rubydoc.info"
        ]
        
        # Parse and validate the URL
        from urllib.parse import urlparse
        parsed_url = urlparse(doc_url)
        
        # Check if domain is in allowlist
        if not any(parsed_url.netloc.endswith(domain) or parsed_url.netloc == domain 
                   for domain in ALLOWED_DOC_DOMAINS):
            logger.warning(f"Blocked documentation URL from untrusted domain: {doc_url}")
            return JsonResponse({"error": "Documentation URL is not from a trusted domain"}, status=403)
        
        # Return the validated URL (frontend will use it in iframe)
        return JsonResponse({
            "url": doc_url,
            "plugin_name": plugin_name,
            "plugin_type": plugin_type
        })
        
    except Exception as e:
        logger.error(f"Error fetching plugin documentation: {e}")
        return JsonResponse({"error": str(e)}, status=500)
