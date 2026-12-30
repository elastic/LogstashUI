#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Agent-facing JSON API: enroll, check-in, cert issue, and config changes."""

from django.http import JsonResponse
from django.core.exceptions import ValidationError
from django.db import transaction
from django.views.decorators.csrf import csrf_exempt

from datetime import datetime, timezone

import base64
import hashlib
import ipaddress
import json
import logging
import os
import secrets

from cryptography.fernet import Fernet

from Common.encryption import encrypt_credential

from .models import ApiKey, Connection as ConnectionTable, EnrollmentToken, Policy
from .agent_modes import (
    build_policy_config,
    managed_ports,
    materialize_simulate_logstash_yml,
    next_managed_instance_id,
    next_simulate_instance_id,
    logstash_via_ui,
    normalize_policy_type,
    simulate_ports,
)

from SNMP.snmp_crud import agent_snmp_names


logger = logging.getLogger(__name__)


def running_in_container() -> bool:
    """True when LogstashUI appears to run inside a container (Docker/Podman/k8s).

    Inside containers, host DNS is often incomplete, so UI→agent callbacks
    should use agent IPs rather than short hostnames or private DNS names.
    Override with ``LOGSTASHUI_IN_CONTAINER=1/0`` when detection is wrong.
    """
    forced = (os.environ.get("LOGSTASHUI_IN_CONTAINER") or "").strip().lower()
    if forced in ("1", "true", "yes", "on"):
        return True
    if forced in ("0", "false", "no", "off"):
        return False
    if os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv"):
        return True
    try:
        with open("/proc/1/cgroup", encoding="utf-8", errors="ignore") as fh:
            text = fh.read()
        for marker in ("docker", "containerd", "kubepods", "libpod", "podman"):
            if marker in text:
                return True
    except OSError:
        pass
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="ignore") as fh:
            text = fh.read()
        if "/docker/" in text or "/containers/" in text:
            return True
    except OSError:
        pass
    return False


def _is_ip_literal(value: str) -> bool:
    try:
        ipaddress.ip_address((value or "").strip())
        return True
    except ValueError:
        return False


def resolve_agent_callback_host(data: dict, *, prefer_ip: bool | None = None) -> str | None:
    """Pick ``Connection.host`` from an enroll/check-in payload.

    When ``prefer_ip`` (default: ``running_in_container()``) is True, prefer
    ``callback_ip`` / IP-literal host so Docker LogstashUI can reach the
    agent without DNS.

    Args:
        data: JSON body from enroll or check-in.
        prefer_ip: Override container detection; None uses auto-detect.

    Returns:
        Hostname or IP to store, or None when no usable value is present.
    """
    if prefer_ip is None:
        prefer_ip = running_in_container()

    host = (data.get("host") or "").strip()
    callback_ip = (data.get("callback_ip") or "").strip()
    blob = data.get("status_blob")
    if isinstance(blob, dict):
        if not host:
            host = (blob.get("callback_host") or "").strip()
        if not callback_ip:
            callback_ip = (blob.get("callback_ip") or "").strip()

    if prefer_ip:
        if _is_ip_literal(callback_ip):
            return callback_ip
        if _is_ip_literal(host):
            return host
        # DNS names from the agent are unreliable inside containers
        return None

    if host:
        return host
    if _is_ip_literal(callback_ip):
        return callback_ip
    return None


def expand_instance_path(path: str | None, instance_id) -> str | None:
    """Expand multi-instance path templates (e.g. ``simulate-{instance_id}/settings``).

    Policy rows may store the template form; ``Connection.instance_id`` is the
    real N.

    Args:
        path: Path that may contain ``{instance_id}``.
        instance_id: Concrete instance number, or None/empty to leave as-is.
    """
    if path is None:
        return None
    if instance_id is None or instance_id == "":
        return path
    return str(path).replace("{instance_id}", str(instance_id))


def _sign_csr_if_present(data: dict) -> dict | None:
    """Sign ``csr_pem`` with the product CA when present.

    Args:
        data: Request JSON that may include ``csr_pem`` or
            ``certificate_signing_request``.

    Returns:
        Dict with ``server_certificate``, ``ca_certificate``, and
        ``certificate_fingerprint``, or None when no CSR / insecure HTTP.

    Raises:
        Exception: CSR signing failed (caller maps this to HTTP 400).
    """
    from LogstashUI.insecure_http import insecure_http

    if insecure_http():
        return None
    csr_pem = data.get("csr_pem") or data.get("certificate_signing_request")
    if not csr_pem:
        return None
    try:
        from Common.product_ca import sign_agent_csr

        signed = sign_agent_csr(csr_pem if isinstance(csr_pem, bytes) else csr_pem.encode("utf-8"))
        return {
            "server_certificate": signed["certificate_pem"],
            "ca_certificate": signed["ca_pem"],
            "certificate_fingerprint": signed["fingerprint_sha256"],
        }
    except Exception as exc:
        logger.error("Failed to sign agent CSR: %s", exc, exc_info=True)
        raise


def _encrypt_for_agent(raw_api_key: str, plaintext: str) -> str:
    """Encrypt a plaintext value for transport to a specific agent.

    Uses the agent's raw API key (SHA-256 → base64) as the Fernet key so
    that only that agent, which holds the same API key, can decrypt it.

    Args:
        raw_api_key: Agent's plaintext API key.
        plaintext: Secret to wrap.
    """
    key = base64.urlsafe_b64encode(hashlib.sha256(raw_api_key.encode("utf-8")).digest())
    return Fernet(key).encrypt(plaintext.encode("utf-8")).decode("utf-8")


def _inbound_key_for_checkin(connection, raw_api_key: str, data: dict) -> dict:
    """Return ``{"inbound_api_key_encrypted": ...}`` when the agent needs its key.

    Generates the connection's inbound key on first use. The agent reports
    ``inbound_api_key_sha256`` of the key it holds; on mismatch the key is
    re-sent wrapped with ``_encrypt_for_agent``.

    Args:
        connection: Agent ``Connection`` row.
        raw_api_key: Agent's plaintext API key (from the check-in header).
        data: Parsed check-in body.
    """
    inbound_key = connection.get_agent_inbound_key()
    if not inbound_key:
        inbound_key = secrets.token_urlsafe(32)
        ConnectionTable.objects.filter(pk=connection.pk).update(
            agent_inbound_key=encrypt_credential(inbound_key)
        )
        logger.info("Generated agent inbound key for connection %s", connection.pk)
    expected = hashlib.sha256(inbound_key.encode("utf-8")).hexdigest()
    if data.get("inbound_api_key_sha256") == expected:
        return {}
    return {"inbound_api_key_encrypted": _encrypt_for_agent(raw_api_key, inbound_key)}


def _build_snmp_changes(connection, policy, raw_api_key, agent_snmp_pipelines, agent_snmp_keystore):
    """Compute the SNMP pipeline/keystore delta for this agent's networks.

    SNMP-managed pipelines/keystore entries are delivered independently of the
    policy revision number so that SNMP deploys never touch policy revision
    history. Comparison uses pre-computed hashes (cheap dict diff).

    Scoping is per-agent, never per-policy: a network's pipelines belong to
    exactly one agent (``Network.agent_connection``), even though many networks
    can share one agent and many agents can share one base policy. Delivering
    the whole policy's SNMP records to every agent on it would make sibling
    agents poll the same devices (duplicate data), so we restrict delivery to
    the pipelines/keys owned by this agent's own networks.

    Args:
        connection: Agent ``Connection`` checking in.
        policy: Assigned ``Policy`` (holds the SNMP records).
        raw_api_key: Agent's raw API key (for encrypting keystore values).
        agent_snmp_pipelines: ``{pipeline_name: pipeline_hash}`` from the agent.
        agent_snmp_keystore: ``{key_name: kv_hash}`` from the agent.

    Returns:
        ``{'pipelines': {...}, 'keystore': {...}}`` or None if no changes.
    """
    agent_snmp_pipelines = agent_snmp_pipelines or {}
    agent_snmp_keystore = agent_snmp_keystore or {}

    own_pipeline_names, own_key_names = agent_snmp_names(connection)

    snmp_pipelines = policy.pipelines.filter(
        managed_by="snmp", name__in=own_pipeline_names
    )
    snmp_keystore = policy.keystore_entries.filter(
        managed_by="snmp", key_name__in=own_key_names
    )

    pipeline_changes = {"set": {}, "delete": []}
    expected_pipeline_names = set()

    for pipeline in snmp_pipelines:
        expected_pipeline_names.add(pipeline.name)
        agent_hash = agent_snmp_pipelines.get(pipeline.name)
        if agent_hash != pipeline.pipeline_hash:
            pipeline_changes["set"][pipeline.name] = {
                "lscl": pipeline.lscl,
                "pipeline_hash": pipeline.pipeline_hash,
                "no_input": pipeline.no_input,
                "non_reloadable": pipeline.non_reloadable,
                "settings": {
                    "pipeline_workers": pipeline.pipeline_workers,
                    "pipeline_batch_size": pipeline.pipeline_batch_size,
                    "pipeline_batch_delay": pipeline.pipeline_batch_delay,
                    "queue_type": pipeline.queue_type,
                    "queue_max_bytes": pipeline.queue_max_bytes,
                    "queue_checkpoint_writes": pipeline.queue_checkpoint_writes,
                },
            }

    for agent_pipeline_name in agent_snmp_pipelines:
        if agent_pipeline_name not in expected_pipeline_names:
            pipeline_changes["delete"].append(agent_pipeline_name)

    keystore_changes = {"set": {}, "delete": []}
    expected_key_names = set()

    for entry in snmp_keystore:
        expected_key_names.add(entry.key_name)
        agent_hash = agent_snmp_keystore.get(entry.key_name)
        if agent_hash != entry.kv_hash:
            plaintext_value = entry.get_key_value()
            if plaintext_value is not None:
                keystore_changes["set"][entry.key_name] = _encrypt_for_agent(
                    raw_api_key, plaintext_value
                )
            else:
                # Can't decrypt the stored secret (e.g. app secret/key rotated or
                # DB corruption). We can't deliver it, so the agent will keep
                # reporting this key out-of-sync (cheap rollup stays "dirty")
                # every cycle. Surface it so it's diagnosable rather than a silent
                # perpetual fetch loop; fix by re-provisioning (redeploy the
                # network) or removing the entry.
                logger.warning(
                    "SNMP keystore entry '%s' on policy '%s' could not be decrypted; "
                    "cannot deliver to agent. Redeploy the owning network to re-provision it.",
                    entry.key_name,
                    policy.name,
                )

    for agent_key_name in agent_snmp_keystore:
        if agent_key_name not in expected_key_names:
            keystore_changes["delete"].append(agent_key_name)

    has_pipeline_changes = bool(pipeline_changes["set"] or pipeline_changes["delete"])
    has_keystore_changes = bool(keystore_changes["set"] or keystore_changes["delete"])

    if not has_pipeline_changes and not has_keystore_changes:
        return None

    return {
        "pipelines": pipeline_changes if has_pipeline_changes else {"set": {}, "delete": []},
        "keystore": keystore_changes if has_keystore_changes else {"set": {}, "delete": []},
    }


def _managed_rollup(pipelines, keystore):
    """Canonical single-hash summary of a managed source's pipeline + keystore maps.

    Used for the cheap per-source "dirty?" check at check-in (Phase 2). MUST
    stay byte-for-byte identical to the agent's implementation
    (``logstashagent.controller._managed_rollup``) so both sides derive the
    same rollup from the same ``{name: hash}`` maps. Built from stored hashes
    only — no decryption — so it is safe to run on every check-in.

    Args:
        pipelines: ``{name: pipeline_hash}``.
        keystore: ``{name: kv_hash}``.
    """
    import hashlib
    parts = []
    for name in sorted(pipelines or {}):
        parts.append(f"p:{name}={pipelines[name]}")
    for name in sorted(keystore or {}):
        parts.append(f"k:{name}={keystore[name]}")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _snmp_desired_hashes(connection, policy):
    """Return the SNMP pipeline/keystore hash maps this agent should have.

    Scoped to the agent's own networks. Uses the same scoping/query as
    ``_build_snmp_changes()`` so the cheap rollup check agrees exactly with
    the delta the fetch would return. No decryption (stored
    ``pipeline_hash`` / ``kv_hash`` only).

    Args:
        connection: Agent ``Connection``.
        policy: Assigned ``Policy``.

    Returns:
        ``(pipelines_map, keystore_map)``.
    """
    own_pipeline_names, own_key_names = agent_snmp_names(connection)
    pipelines = {
        p.name: p.pipeline_hash
        for p in policy.pipelines.filter(managed_by="snmp", name__in=own_pipeline_names)
    }
    keystore = {
        e.key_name: e.kv_hash
        for e in policy.keystore_entries.filter(managed_by="snmp", key_name__in=own_key_names)
    }
    return pipelines, keystore


def _snmp_changes_available(connection, policy, agent_rollup):
    """True when this agent's SNMP rollup differs from the desired state.

    No decryption, no payload building. The actual delta is fetched via
    ``get_config_changes`` when this returns True.

    Args:
        connection: Agent ``Connection``.
        policy: Assigned ``Policy``.
        agent_rollup: Rollup hash reported at check-in.
    """
    desired_pipelines, desired_keystore = _snmp_desired_hashes(connection, policy)
    expected_rollup = _managed_rollup(desired_pipelines, desired_keystore)
    return expected_rollup != (agent_rollup or _managed_rollup({}, {}))


def _unowned_pipelines(policy, agent_pipelines):
    """Return the names of reported pipelines that the agent did not create.

    Agents store the server's ``pipeline_hash`` for every pipeline they write,
    so an empty ``config_hash`` means the file was already on the host or was
    added by hand. SIMULATE agents are skipped: they write unhashed simulation
    files into their own isolated ``conf.d``.

    Args:
        policy: Policy assigned to the connection.
        agent_pipelines: ``{name: {"config_hash": str, ...}}`` from the agent.

    Returns:
        Sorted list of pipeline names.

    Examples:
        >>> _unowned_pipelines(policy, {"a": {"config_hash": ""}, "b": {"config_hash": "x"}})
        ['a']
    """
    if normalize_policy_type(policy.policy_type) == Policy.PolicyType.SIMULATE:
        return []
    return sorted(
        name for name, entry in agent_pipelines.items() if not (entry or {}).get("config_hash")
    )


def _pipeline_overwrite_held(connection, unowned):
    """Record unowned pipelines and decide whether the sync must wait.

    An approval covers only the pipeline names the admin saw; any other name
    starts a new hold. It stays valid until the agent has applied the policy,
    because one rollout can take several fetches (for example while a Logstash
    version downloads). ``check_in`` clears it afterwards.

    Args:
        connection: Agent ``Connection`` requesting its changes.
        unowned: Names from ``_unowned_pipelines``.

    Returns:
        True when nothing may be sent to the agent yet.
    """
    with transaction.atomic():
        rows = ConnectionTable.objects.filter(pk=connection.pk)
        hold = rows.select_for_update().values_list("pipeline_hold", flat=True).get()

        if not unowned:
            if hold is not None:
                rows.update(pipeline_hold=None)
            return False

        if hold and hold.get("approved") and set(unowned) <= set(hold["pipelines"]):
            if not hold.get("delivered"):
                rows.update(pipeline_hold={**hold, "delivered": True})
            return False

        if not hold or hold.get("approved") or hold["pipelines"] != unowned:
            rows.update(pipeline_hold={"pipelines": unowned, "approved": False, "delivered": False})
            logger.warning(
                "Holding policy sync for connection %s: approval needed to overwrite existing pipelines %r",
                connection.pk,
                unowned,
            )
        return True


@csrf_exempt
def enroll(request):
    """Enroll a Logstash Agent using an enrollment token.

    Validates the token, creates (or replaces) the ``Connection``, and
    issues an agent API key. EMBEDDED policy enroll is rejected.

    Returns:
        JSON with ``api_key``, ``policy_id``, ``connection_id``,
        ``policy_config`` (and optional cert fields); 400/401/405/500
        on error.

    Examples:
        # POST body
        payload = {
            "enrollment_token": "<base64 json {enrollment_token}>",
            "host": "agent.example.com",
            "agent_id": "uuid",
            "callback_ip": "10.0.0.8",  # optional; preferred in containers
            "csr_pem": "-----BEGIN CERTIFICATE REQUEST-----...",  # optional
        }
        # 200
        # {
        #   "success": True,
        #   "api_key": "<raw>",
        #   "policy_id": 1,
        #   "connection_id": 12,
        #   "policy_config": {...},
        # }
    """
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Method not allowed"}, status=405)

    try:
        data = json.loads(request.body)
        encoded_token = data.get("enrollment_token")
        host = data.get("host")
        agent_id = data.get("agent_id")

        if not encoded_token or not host or not agent_id:
            return JsonResponse(
                {
                    "success": False,
                    "error": "Missing required fields: enrollment_token, host, agent_id",
                },
                status=400,
            )

        try:
            decoded_json = base64.b64decode(encoded_token.encode("utf-8")).decode("utf-8")
            token_payload = json.loads(decoded_json)
        except Exception as exc:
            logger.error(f"Failed to decode enrollment token: {exc}")
            return JsonResponse({"success": False, "error": "Invalid enrollment token format"}, status=400)

        enrollment_token = token_payload.get("enrollment_token")
        if not enrollment_token:
            return JsonResponse({"success": False, "error": "Invalid token payload"}, status=400)

        try:
            enrollment_token_obj = EnrollmentToken.objects.get(token=enrollment_token)
        except EnrollmentToken.DoesNotExist:
            return JsonResponse({"success": False, "error": "Invalid enrollment token"}, status=401)

        policy = enrollment_token_obj.policy
        if policy.policy_type == Policy.PolicyType.EMBEDDED:
            return JsonResponse(
                {
                    "success": False,
                    "error": "Cannot enroll against the Embedded policy; it is reserved for the Docker sim node",
                },
                status=400,
            )

        try:
            existing_connection = ConnectionTable.objects.filter(agent_id=agent_id).first()
            if existing_connection:
                logger.info(
                    f"Agent {agent_id} is re-enrolling. Deleting old connection {existing_connection.id}"
                )
                existing_connection.delete()
        except Exception as exc:
            logger.warning(f"Error checking for existing agent_id: {exc}")

        try:
            instance_id = None
            agent_api_port = None
            logstash_api_port = None
            ptype = normalize_policy_type(policy.policy_type)
            if ptype == Policy.PolicyType.SIMULATE:
                instance_id = next_simulate_instance_id()
                agent_api_port, logstash_api_port = simulate_ports(instance_id, policy)
            elif ptype == Policy.PolicyType.MANAGED:
                instance_id = next_managed_instance_id()
                agent_api_port, logstash_api_port = managed_ports(instance_id, policy)

            # host = IP (preferred in container) or FQDN for UI→agent callbacks;
            # host_short for display labels only.
            callback_host = resolve_agent_callback_host(data) or (host or "").strip()
            host_short = (data.get("host_short") or "").strip()
            if not host_short:
                if _is_ip_literal(callback_host):
                    host_short = callback_host
                else:
                    host_short = (
                        callback_host.split(".")[0]
                        if callback_host and "." in callback_host
                        else callback_host
                    )
            if ptype == Policy.PolicyType.SIMULATE:
                conn_name = f"{host_short}-simulate-{instance_id}"
            elif ptype == Policy.PolicyType.MANAGED:
                conn_name = f"{host_short}-managed-{instance_id}"
            else:
                conn_name = host_short or callback_host
            # Key this UI presents when calling the agent's /_logstash/* API
            inbound_api_key = secrets.token_urlsafe(32)
            connection = ConnectionTable.objects.create(
                name=conn_name,
                connection_type="AGENT",
                host=callback_host,
                agent_id=agent_id,
                is_active=True,
                policy=policy,
                instance_id=instance_id,
                agent_api_port=agent_api_port,
                logstash_api_port=logstash_api_port,
                agent_inbound_key=inbound_api_key,
            )

            raw_api_key = secrets.token_urlsafe(32)
            ApiKey.objects.create(connection=connection, api_key=raw_api_key)

            policy_config = build_policy_config(policy, instance_id=instance_id)

            logger.info(
                f"Agent enrolled successfully with host '{host}', agent_id '{agent_id}', "
                f"policy '{policy.name}' type={policy.policy_type}"
                + (f" instance_id={instance_id}" if instance_id else "")
            )

            response_body = {
                "success": True,
                "api_key": raw_api_key,
                "inbound_api_key": inbound_api_key,
                "policy_id": policy.id,
                "connection_id": connection.id,
                "policy_config": policy_config,
            }
            try:
                cert_part = _sign_csr_if_present(data)
                if cert_part:
                    response_body.update(cert_part)
            except Exception as exc:
                return JsonResponse(
                    {"success": False, "error": f"Failed to sign agent certificate: {exc}"},
                    status=400,
                )

            return JsonResponse(response_body)
        except Exception as exc:
            logger.error(f"Error creating connection during enrollment: {exc}")
            return JsonResponse(
                {"success": False, "error": f"Failed to create connection: {exc}"},
                status=500,
            )

    except json.JSONDecodeError:
        return JsonResponse({"success": False, "error": "Invalid JSON data"}, status=400)
    except Exception as exc:
        logger.error(f"Error during enrollment: {exc}")
        return JsonResponse({"success": False, "error": str(exc)}, status=500)


@csrf_exempt
def issue_server_cert(request):
    """Issue a product-CA-signed agent server certificate from a CSR.

    Auth (one of):

      - ``Authorization: ApiKey <key>`` + ``connection_id`` (enrolled agents)
      - ``X-LogstashUI-Agent-Csr-Secret`` matching
        ``LOGSTASHUI_AGENT_CSR_SECRET`` (compose/embedded bootstrap without
        re-enroll)

    Returns:
        JSON with PEM certs and fingerprint, or ``{"success": True}`` under
        insecure HTTP; 400/401/405/500 on error.

    Examples:
        # POST body
        payload = {
            "csr_pem": "-----BEGIN CERTIFICATE REQUEST-----...",
            "connection_id": 12,  # when using ApiKey auth
        }
        # 200
        # {
        #   "success": True,
        #   "server_certificate": "-----BEGIN CERTIFICATE-----...",
        #   "ca_certificate": "-----BEGIN CERTIFICATE-----...",
        #   "certificate_fingerprint": "<sha256>",
        # }
    """
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Method not allowed"}, status=405)

    try:
        data = json.loads(request.body)
        csr_pem = data.get("csr_pem") or data.get("certificate_signing_request")
        if not csr_pem:
            return JsonResponse({"success": False, "error": "Missing csr_pem"}, status=400)

        authorized = False
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("ApiKey "):
            raw_api_key = auth_header[7:]
            connection_id = data.get("connection_id")
            if connection_id and raw_api_key:
                try:
                    connection = ConnectionTable.objects.get(id=connection_id)
                    api_key_obj = connection.api_keys.first()
                    if api_key_obj and api_key_obj.verify_api_key(raw_api_key):
                        authorized = True
                except ConnectionTable.DoesNotExist:
                    pass

        if not authorized:
            import os

            expected = (os.environ.get("LOGSTASHUI_AGENT_CSR_SECRET") or "").strip()
            provided = (
                request.headers.get("X-LogstashUI-Agent-Csr-Secret")
                or data.get("agent_csr_secret")
                or ""
            ).strip()
            if expected and provided and secrets.compare_digest(expected, provided):
                authorized = True

        if not authorized:
            return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

        from LogstashUI.insecure_http import insecure_http

        if insecure_http():
            return JsonResponse({"success": True})

        from Common.product_ca import sign_agent_csr

        signed = sign_agent_csr(csr_pem if isinstance(csr_pem, bytes) else csr_pem.encode("utf-8"))
        return JsonResponse(
            {
                "success": True,
                "server_certificate": signed["certificate_pem"],
                "ca_certificate": signed["ca_pem"],
                "certificate_fingerprint": signed["fingerprint_sha256"],
            }
        )
    except json.JSONDecodeError:
        return JsonResponse({"success": False, "error": "Invalid JSON data"}, status=400)
    except ValueError as exc:
        return JsonResponse({"success": False, "error": str(exc)}, status=400)
    except Exception as exc:
        logger.error(f"Error issuing server cert: {exc}", exc_info=True)
        return JsonResponse({"success": False, "error": str(exc)}, status=500)


@csrf_exempt
def check_in(request):
    """Record an agent check-in and return desired policy/runtime state.

    Authenticates via ``Authorization: ApiKey <key>`` plus ``connection_id``.
    Updates ``last_check_in``, optional host/status, and flags SNMP dirty
    without building the delta (that happens in ``get_config_changes``).

    Returns:
        JSON with revision, paths, ``logstash_via_ui``, ``restart``,
        ``managed_changes_available``; 400/401/405/500 on error.

    Examples:
        # POST body
        payload = {
            "connection_id": 12,
            "host": "agent.example.com",
            "status_blob": {"agent_version": "0.5.2", "logstash_api": {"version": "9.4.3"}},
            "managed_state_hashes": {"snmp": "<rollup>"},
        }
        # 200
        # {
        #   "success": True,
        #   "current_revision_number": 3,
        #   "logstash_via_ui": False,
        #   "restart": False,
        #   "managed_changes_available": {"snmp": False},
        # }
    """
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Method not allowed"}, status=405)

    try:
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("ApiKey "):
            return JsonResponse(
                {
                    "success": False,
                    "error": "Missing or invalid Authorization header. Expected: 'Authorization: ApiKey <key>'",
                },
                status=401,
            )

        raw_api_key = auth_header[7:]
        if not raw_api_key:
            return JsonResponse({"success": False, "error": "API key is empty"}, status=401)

        data = json.loads(request.body)
        if not isinstance(data, dict):
            return JsonResponse({"success": False, "error": "Expected a JSON object"}, status=400)
        connection_id = data.get("connection_id")
        if not connection_id:
            return JsonResponse({"success": False, "error": "Missing connection_id"}, status=400)

        try:
            connection = ConnectionTable.objects.select_related("policy").get(id=connection_id)
        except ConnectionTable.DoesNotExist:
            return JsonResponse({"success": False, "error": "Invalid connection_id"}, status=401)

        api_key_obj = connection.api_keys.first()
        if not api_key_obj or not api_key_obj.verify_api_key(raw_api_key):
            return JsonResponse({"success": False, "error": "Invalid API key"}, status=401)

        connection.last_check_in = datetime.now(timezone.utc)
        updates = {"last_check_in": connection.last_check_in, "updated_at": connection.last_check_in}

        # Connection.host must be reachable from this UI process. In containers
        # prefer the agent callback IP (DNS is unpredictable); otherwise accept host.
        new_host = resolve_agent_callback_host(data)
        if new_host and new_host != connection.host:
            old_host = connection.host or ""
            connection.host = new_host
            updates["host"] = new_host
            logger.info(
                "Updated connection %s host %r → %r (callback reachability%s)",
                connection_id,
                old_host,
                new_host,
                ", container IP preferred" if running_in_container() else "",
            )

        status_blob = data.get("status_blob")
        if status_blob is not None and not isinstance(status_blob, dict):
            return JsonResponse({"success": False, "error": "status_blob must be an object"}, status=400)
        if status_blob:
            connection.status_blob = status_blob
            updates["status_blob"] = status_blob
            # Surface resolved Logstash version for the LS pill and the sim
            # target dropdown. logstash_api.version comes from the running
            # instance's own API and is the only key that tracks a version
            # change on the host, so it leads. The bare logstash_version key is
            # the policy-*desired* version everywhere else (see
            # build_policy_config and the check-in response below), so it is the
            # weakest signal and must stay last.
            api_blob = status_blob.get("logstash_api")
            resolved = (
                (api_blob.get("version") if isinstance(api_blob, dict) else None)
                or status_blob.get("logstash_version_resolved")
                or status_blob.get("logstash_version")
            )
            # Only overwrite on a truthy value: a check-in sent while Logstash
            # is stopped reports nothing, and blanking the column would drop the
            # last known version out of the UI.
            if resolved:
                connection.logstash_version_resolved = str(resolved)[:64]
                updates["logstash_version_resolved"] = connection.logstash_version_resolved
            if status_blob.get("agent_api_port") is not None:
                try:
                    connection.agent_api_port = int(status_blob["agent_api_port"])
                    updates["agent_api_port"] = connection.agent_api_port
                except (TypeError, ValueError):
                    pass
            if status_blob.get("logstash_api_port") is not None:
                try:
                    connection.logstash_api_port = int(status_blob["logstash_api_port"])
                    updates["logstash_api_port"] = connection.logstash_api_port
                except (TypeError, ValueError):
                    pass

        # Validate only heartbeat fields; full_clean also validates unrelated
        # administrative settings and performs extra database lookups.
        for name, value in updates.items():
            ConnectionTable._meta.get_field(name).clean(value, connection)
        ConnectionTable.objects.filter(pk=connection.pk).update(**updates)

        # Consume an observed restart flag atomically. A normal heartbeat must
        # not overwrite a restart requested after we loaded the connection.
        should_restart = False
        if connection.restart_on_next_checkin:
            should_restart = bool(ConnectionTable.objects.filter(
                pk=connection.pk, restart_on_next_checkin=True
            ).update(restart_on_next_checkin=False))

        logger.debug("Agent check-in: connection_id=%s, agent_id=%s", connection_id, connection.agent_id)

        policy = connection.policy
        if not policy:
            return JsonResponse({"success": False, "error": "No policy assigned to this connection"}, status=400)

        # Cheap per-source "dirty?" check (Phase 2). SNMP deltas are NOT built
        # here anymore (no decryption on check-in); when this flag is set the
        # agent fetches the actual delta via GetConfigChanges alongside the
        # policy delta, so both apply in one merged pass. Detection is a rollup
        # hash compare over stored hashes, independent of the policy revision.
        managed_state_hashes = data.get("managed_state_hashes", {}) or {}
        managed_changes_available = {
            "snmp": _snmp_changes_available(connection, policy, managed_state_hashes.get("snmp")),
        }

        # The agent has applied what an admin approved, so the approval is used up.
        # Pipelines added to the host later need a new one.
        hold = connection.pipeline_hold
        if (
            hold
            and hold.get("delivered")
            and data.get("revision_number") == policy.current_revision_number
            and not managed_changes_available["snmp"]
        ):
            ConnectionTable.objects.filter(pk=connection.pk).update(pipeline_hold=None)

        iid = connection.instance_id
        response_payload = {
            "success": True,
            "message": "Check-in successful",
            "timestamp": connection.last_check_in.isoformat(),
            "current_revision_number": policy.current_revision_number,
            "settings_path": expand_instance_path(policy.settings_path, iid),
            "logs_path": expand_instance_path(policy.logs_path, iid),
            "binary_path": expand_instance_path(policy.binary_path, iid),
            # Desired Logstash runtime (agent applies VERSION download when these change)
            "logstash_source": getattr(policy, "logstash_source", None) or "SYSTEM",
            "logstash_version": getattr(policy, "logstash_version", None) or "",
            "logstash_download_dir": expand_instance_path(
                getattr(policy, "logstash_download_dir", None)
                or "/opt/logstash-agent/logstash-versions",
                iid,
            ),
            # True => fetch the tarball from LogstashUI's proxy, not artifacts.elastic.co
            "logstash_via_ui": logstash_via_ui(policy),
            "restart": should_restart,
            "desired_agent_version": connection.desired_agent_version,
            "managed_changes_available": managed_changes_available,
        }

        # Upgrade path: deliver the agent-API inbound key to agents enrolled before
        # it existed, or whose copy drifted (fingerprint mismatch).
        inbound_part = _inbound_key_for_checkin(connection, raw_api_key, data)
        if inbound_part:
            response_payload.update(inbound_part)

        # Upgrade path: agent without server cert sends CSR; re-issue without re-enroll
        try:
            cert_part = _sign_csr_if_present(data)
            if cert_part:
                response_payload.update(cert_part)
                logger.info(
                    "Issued/re-issued agent server cert on check-in connection_id=%s",
                    connection_id,
                )
        except Exception as exc:
            return JsonResponse(
                {"success": False, "error": f"Failed to sign agent certificate: {exc}"},
                status=400,
            )

        return JsonResponse(response_payload)

    except ValidationError as exc:
        return JsonResponse({"success": False, "error": "; ".join(exc.messages)}, status=400)
    except json.JSONDecodeError:
        return JsonResponse({"success": False, "error": "Invalid JSON data"}, status=400)
    except Exception as exc:
        logger.error(f"Error during check-in: {exc}")
        return JsonResponse({"success": False, "error": str(exc)}, status=500)


@csrf_exempt
def get_config_changes(request):
    """Compare agent-side config with the assigned policy and return updates.

    Authenticates via API key + ``connection_id``. User pipelines/keystore
    ride the policy channel; SNMP deltas are included in the same response
    when that source is dirty. Unchanged fields are ``false``.

    While the host has pipelines the agent did not create and no admin has
    approved overwriting them, nothing is sent. The reply is then
    ``{success: false, held: true, message, pipelines}`` with status 200.
    ``success`` must be false: agents record the revision as applied after any
    successful reply, even an empty one, and would stop asking.

    Returns:
        JSON ``{success, changes, policy_name, current_revision}`` plus
        optional ``snmp_changes``; 400/401/404/405/500 on error.

    Examples:
        # POST body (hashes of current on-disk state)
        payload = {
            "connection_id": 12,
            "logstash_yml_hash": "<sha256>",
            "jvm_options_hash": "<sha256>",
            "log4j2_properties_hash": "<sha256>",
            "keystore": {"MY_KEY": "<kv_hash>"},
            "pipelines": {"main": {"config_hash": "<pipeline_hash>"}},
            "snmp_pipelines": {},
            "snmp_keystore": {},
        }
        # 200 changes values are False when unchanged, or the new content
    """
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Method not allowed"}, status=405)

    try:
        data = json.loads(request.body)
        connection_id = data.get("connection_id")
        if not connection_id:
            return JsonResponse({"success": False, "error": "Connection ID is required"}, status=400)

        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("ApiKey "):
            return JsonResponse({"success": False, "error": "Invalid authorization header"}, status=401)

        raw_api_key = auth_header.replace("ApiKey ", "").strip()

        try:
            connection = ConnectionTable.objects.get(id=connection_id, connection_type="AGENT")
        except ConnectionTable.DoesNotExist:
            return JsonResponse({"success": False, "error": "Connection not found"}, status=404)

        try:
            api_key_obj = connection.api_keys.first()
            if not api_key_obj or not api_key_obj.verify_api_key(raw_api_key):
                return JsonResponse({"success": False, "error": "Invalid API key"}, status=401)
        except Exception as exc:
            logger.error(f"API key verification error: {exc}")
            return JsonResponse({"success": False, "error": "Authentication failed"}, status=401)

        agent_logstash_yml_hash = data.get("logstash_yml_hash", "")
        agent_jvm_options_hash = data.get("jvm_options_hash", "")
        agent_log4j2_properties_hash = data.get("log4j2_properties_hash", "")
        agent_settings_path = data.get("settings_path", "")
        agent_logs_path = data.get("logs_path", "")
        agent_binary_path = data.get("binary_path", "")
        agent_keystore_password_hash = data.get("keystore_password_hash", "")
        agent_logstash_source = (data.get("logstash_source") or "SYSTEM").upper()
        agent_logstash_version = data.get("logstash_version") or ""
        agent_logstash_download_dir = data.get("logstash_download_dir") or ""
        agent_logstash_via_ui = bool(data.get("logstash_via_ui", False))

        if not connection.policy:
            return JsonResponse({"success": False, "error": "No policy assigned to this connection"}, status=400)

        policy = connection.policy
        agent_pipelines = data.get("pipelines", {})

        unowned = _unowned_pipelines(policy, agent_pipelines)
        if _pipeline_overwrite_held(connection, unowned):
            return JsonResponse(
                {
                    "success": False,
                    "held": True,
                    "message": (
                        "Policy sync is on hold. An admin must approve overwriting existing "
                        f"pipelines in LogstashUI: {', '.join(unowned)}"
                    ),
                    "pipelines": unowned,
                }
            )

        changes = {}
        iid = connection.instance_id
        desired_settings = expand_instance_path(policy.settings_path, iid)
        desired_logs = expand_instance_path(policy.logs_path, iid)
        desired_binary = expand_instance_path(policy.binary_path, iid)
        desired_download = expand_instance_path(
            getattr(policy, "logstash_download_dir", None)
            or "/opt/logstash-agent/logstash-versions",
            iid,
        )

        # Multi-instance: materialize nested api.http.port + {instance_id} paths
        # before hash-compare / push so agents never re-apply template port 9560.
        desired_logstash_yml = policy.logstash_yml or ""
        if iid is not None:
            ls_port = connection.logstash_api_port
            if not ls_port:
                ptype = normalize_policy_type(policy.policy_type)
                if ptype == Policy.PolicyType.MANAGED:
                    _, ls_port = managed_ports(int(iid), policy)
                else:
                    _, ls_port = simulate_ports(int(iid), policy)
            desired_logstash_yml = materialize_simulate_logstash_yml(
                policy.logstash_yml or "",
                int(ls_port),
                instance_id=int(iid),
            )
        desired_yml_hash = hashlib.sha256(
            desired_logstash_yml.encode("utf-8")
        ).hexdigest()
        changes["logstash_yml"] = (
            desired_logstash_yml
            if agent_logstash_yml_hash != desired_yml_hash
            else False
        )
        changes["jvm_options"] = policy.jvm_options if agent_jvm_options_hash != policy.jvm_options_hash else False
        changes["log4j2_properties"] = (
            policy.log4j2_properties if agent_log4j2_properties_hash != policy.log4j2_properties_hash else False
        )
        changes["settings_path"] = desired_settings if agent_settings_path != desired_settings else False
        changes["logs_path"] = desired_logs if agent_logs_path != desired_logs else False
        changes["binary_path"] = desired_binary if agent_binary_path != desired_binary else False

        # Desired Logstash runtime for simulate/managed VERSION/SYSTEM switches
        policy_source = (getattr(policy, "logstash_source", None) or "SYSTEM").upper()
        policy_version = getattr(policy, "logstash_version", None) or ""
        policy_download_dir = desired_download
        if policy_download_dir.startswith("/opt/LogstashAgent"):
            policy_download_dir = "/opt/logstash-agent" + policy_download_dir[
                len("/opt/LogstashAgent") :
            ]
        policy_via_ui = logstash_via_ui(policy)
        runtime_changed = (
            agent_logstash_source != policy_source
            or (policy_source == "VERSION" and agent_logstash_version != policy_version)
            or (
                policy_source == "VERSION"
                and (agent_logstash_download_dir or policy_download_dir)
                and agent_logstash_download_dir != policy_download_dir
            )
            # Toggling the checkbox alone must re-materialize, or the agent keeps
            # pulling from whichever source it used last.
            or (policy_source == "VERSION" and agent_logstash_via_ui != policy_via_ui)
            or (policy_source == "SYSTEM" and agent_binary_path != policy.binary_path)
        )
        if runtime_changed:
            changes["logstash_runtime"] = {
                "source": policy_source,
                "version": policy_version,
                "download_dir": policy_download_dir,
                "binary_path": policy.binary_path,
                "via_ui": policy_via_ui,
            }
        else:
            changes["logstash_runtime"] = False

        agent_keystore = data.get("keystore", {})
        policy_keystore_entries = policy.keystore_entries.all()
        policy_keystore = {
            entry.key_name: {"hash": entry.kv_hash, "value": entry.get_key_value()}
            for entry in policy_keystore_entries
        }
        # SNMP-managed keystore entries are synced via the check-in loop. Exclude
        # them from "set" here, but keep them in the delete guard (policy_keystore
        # holds all names) so they are never deleted by this channel.
        snmp_key_names = set(
            policy.keystore_entries.filter(managed_by="snmp").values_list("key_name", flat=True)
        )
        # The policy channel owns ONLY user-authored keys. On a keystore-password
        # change the physical keystore is rebuilt from scratch, so we must rebuild
        # it from user keys only -- pushing every policy SNMP key here would leak
        # sibling agents' secrets (an agent must only ever hold its own networks'
        # SNMP keys, which arrive separately via the agent-scoped check-in loop).
        user_key_names = set(
            policy.keystore_entries.filter(managed_by="user").values_list("key_name", flat=True)
        )

        keystore_changes = {"set": {}, "delete": []}

        for agent_key_name, agent_hash in agent_keystore.items():
            if agent_key_name in policy_keystore:
                if agent_key_name in snmp_key_names:
                    continue
                if agent_hash != policy_keystore[agent_key_name]["hash"]:
                    plaintext_value = policy_keystore[agent_key_name]["value"]
                    keystore_changes["set"][agent_key_name] = _encrypt_for_agent(raw_api_key, plaintext_value)
            else:
                keystore_changes["delete"].append(agent_key_name)

        for policy_key_name, policy_key_data in policy_keystore.items():
            if policy_key_name in snmp_key_names:
                continue
            if policy_key_name not in agent_keystore:
                keystore_changes["set"][policy_key_name] = _encrypt_for_agent(
                    raw_api_key,
                    policy_key_data["value"],
                )

        # Keystore password protocol for the agent:
        #   false  → no change
        #   null   → clear (migrate to unauthenticated; policy has no password)
        #   string → encrypted password to apply (set/rotate)
        if policy.keystore_password:
            if agent_keystore_password_hash != policy.keystore_password_hash:
                plaintext_password = policy.get_keystore_password()
                changes["keystore_password"] = _encrypt_for_agent(raw_api_key, plaintext_password)
                forced_set = {
                    policy_key_name: _encrypt_for_agent(raw_api_key, policy_key_data["value"])
                    for policy_key_name, policy_key_data in policy_keystore.items()
                    if policy_key_name in user_key_names
                }
                if forced_set or keystore_changes.get("delete"):
                    changes["keystore"] = {
                        "set": forced_set,
                        "delete": keystore_changes.get("delete", []),
                    }
                else:
                    changes["keystore"] = False
            else:
                changes["keystore_password"] = False
                changes["keystore"] = (
                    keystore_changes
                    if (keystore_changes["set"] or keystore_changes["delete"])
                    else False
                )
        else:
            # Policy wants unauthenticated keystore
            if agent_keystore_password_hash:
                changes["keystore_password"] = None
            else:
                changes["keystore_password"] = False
            changes["keystore"] = (
                keystore_changes
                if (keystore_changes["set"] or keystore_changes["delete"])
                else False
            )

        policy_pipelines_qs = policy.pipelines.all()
        # SNMP-managed pipelines are synced via the check-in loop, not this
        # channel. Exclude them from "set" so the two channels don't fight, but
        # guard "delete" against ALL policy pipeline names (including SNMP) so we
        # never delete an SNMP pipeline the agent reports in its regular state.
        all_pipeline_names = set(policy_pipelines_qs.values_list("name", flat=True))
        pipeline_changes = {"set": {}, "delete": []}

        for agent_pipeline_name in agent_pipelines:
            if agent_pipeline_name not in all_pipeline_names:
                pipeline_changes["delete"].append(agent_pipeline_name)

        for pipeline in policy_pipelines_qs.exclude(managed_by="snmp"):
            agent_entry = agent_pipelines.get(pipeline.name)
            needs_update = agent_entry is None or agent_entry.get("config_hash") != pipeline.pipeline_hash
            if needs_update:
                pipeline_changes["set"][pipeline.name] = {
                    "lscl": pipeline.lscl,
                    "pipeline_hash": pipeline.pipeline_hash,
                    "no_input": pipeline.no_input,
                    "non_reloadable": pipeline.non_reloadable,
                    "settings": {
                        "pipeline_workers": pipeline.pipeline_workers,
                        "pipeline_batch_size": pipeline.pipeline_batch_size,
                        "pipeline_batch_delay": pipeline.pipeline_batch_delay,
                        "queue_type": pipeline.queue_type,
                        "queue_max_bytes": pipeline.queue_max_bytes,
                        "queue_checkpoint_writes": pipeline.queue_checkpoint_writes,
                    },
                }

        changes["pipelines"] = (
            pipeline_changes if (pipeline_changes["set"] or pipeline_changes["delete"]) else False
        )

        # SNMP-managed deltas ride along in this same fetch (Phase 2). The agent
        # calls GetConfigChanges whenever check-in flagged policy OR snmp as
        # dirty, so both are applied together in one merged pass / one restart.
        # This is where the (agent-scoped) decrypt + re-encrypt happens — only
        # for changed keys, and only when something is actually dirty.
        snmp_changes = _build_snmp_changes(
            connection,
            policy,
            raw_api_key,
            data.get("snmp_pipelines", {}),
            data.get("snmp_keystore", {}),
        )

        config_statuses = ", ".join(
            [
                f"logstash_yml={'CHANGED' if changes.get('logstash_yml') else 'unchanged'}",
                f"jvm={'CHANGED' if changes.get('jvm_options') else 'unchanged'}",
                f"log4j2={'CHANGED' if changes.get('log4j2_properties') else 'unchanged'}",
                f"settings_path={'CHANGED' if changes.get('settings_path') else 'unchanged'}",
                f"logs_path={'CHANGED' if changes.get('logs_path') else 'unchanged'}",
                f"binary_path={'CHANGED' if changes.get('binary_path') else 'unchanged'}",
                f"logstash_runtime={'CHANGED' if changes.get('logstash_runtime') else 'unchanged'}",
            ]
        )
        keystore_summary = (
            f"CHANGED (set={list(changes['keystore']['set'].keys())}, delete={changes['keystore']['delete']})"
            if changes.get("keystore")
            else "unchanged"
        )
        pipeline_summary = (
            f"CHANGED (set={list(changes['pipelines']['set'].keys())}, delete={changes['pipelines']['delete']})"
            if changes.get("pipelines")
            else "unchanged"
        )
        logger.info(
            f"Config change check conn={connection_id}: [{config_statuses}] "
            f"keystore(agent={len(agent_keystore)}, policy={policy_keystore_entries.count()}, {keystore_summary}) "
            f"pipelines(agent={len(agent_pipelines)}, policy={policy_pipelines_qs.count()}, {pipeline_summary})"
        )

        response = {
            "success": True,
            "changes": changes,
            "policy_name": policy.name,
            "current_revision": policy.current_revision_number,
        }
        if snmp_changes is not None:
            response["snmp_changes"] = snmp_changes

        return JsonResponse(response)

    except json.JSONDecodeError:
        return JsonResponse({"success": False, "error": "Invalid JSON data"}, status=400)
    except Exception as exc:
        logger.error(f"Error checking config changes: {exc}")
        return JsonResponse({"success": False, "error": str(exc)}, status=500)
