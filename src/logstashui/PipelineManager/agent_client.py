#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Credentials for UI → LogstashAgent API calls.

Every agent ``/_logstash/*`` route requires ``Authorization: ApiKey <key>``:

- Enrolled agents: per-connection ``Connection.agent_inbound_key``, issued at
  enrollment or delivered (encrypted) on check-in.
- Embedded agent (compose / local, never enrolled): ``settings.LOGSTASH_AGENT_API_KEY``,
  shared with the agent via the ``LOGSTASH_AGENT_API_KEY`` env var.

The embedded key is never sent to an enrolled (remote) agent.
"""

import logging
import threading
from urllib.parse import urlparse

from django.conf import settings

logger = logging.getLogger(__name__)


def _embedded_headers() -> dict:
    key = getattr(settings, "LOGSTASH_AGENT_API_KEY", None)
    if not key:
        logger.warning("LOGSTASH_AGENT_API_KEY is not set; embedded agent calls will be rejected")
        return {}
    return {"Authorization": f"ApiKey {key}"}


def agent_auth_headers(connection=None) -> dict:
    """Return the auth header for calling an agent.

    Args:
        connection: ``Connection`` instance, connection id, or None for the
            embedded agent at ``settings.LOGSTASH_AGENT_URL``.
    """
    if connection is None:
        return _embedded_headers()

    from PipelineManager.agent_modes import is_embedded_connection
    from PipelineManager.models import Connection

    if not isinstance(connection, Connection):
        connection = Connection.objects.select_related("policy").filter(pk=connection).first()
        if connection is None:
            return {}
    if is_embedded_connection(connection):
        return _embedded_headers()

    key = connection.get_agent_inbound_key()
    if not key:
        logger.warning(
            "Connection %s has no agent inbound key yet (delivered on next check-in)",
            connection.pk,
        )
        return {}
    return {"Authorization": f"ApiKey {key}"}


def resolve_agent_base_url(connection=None) -> str | None:
    """Resolve the HTTP/HTTPS base URL for calling an agent's FastAPI port."""
    from LogstashUI.insecure_http import force_http_url
    from PipelineManager.agent_modes import (
        EMBEDDED_AGENT_API_PORT,
        MANAGED_AGENT_API_BASE,
        PACKAGED_AGENT_API_PORT,
        SIMULATE_AGENT_API_BASE,
        is_embedded_connection,
        normalize_policy_type,
    )
    from PipelineManager.models import Connection, Policy

    if connection is None:
        url = getattr(settings, "LOGSTASH_AGENT_URL", None)
        return force_http_url(url) if url else None

    if not isinstance(connection, Connection):
        connection = Connection.objects.select_related("policy").filter(pk=connection).first()
        if connection is None:
            return None

    if is_embedded_connection(connection):
        url = getattr(settings, "LOGSTASH_AGENT_URL", None)
        if url:
            return force_http_url(url)

    host = (connection.host or "").strip()
    if not host:
        return None

    port = connection.agent_api_port
    if port is None:
        ptype = normalize_policy_type(getattr(connection.policy, "policy_type", None))
        iid = connection.instance_id or 0
        if ptype == Policy.PolicyType.EMBEDDED:
            port = EMBEDDED_AGENT_API_PORT
        elif ptype == Policy.PolicyType.SIMULATE:
            port = SIMULATE_AGENT_API_BASE + iid
        elif ptype == Policy.PolicyType.MANAGED:
            port = MANAGED_AGENT_API_BASE + iid
        else:
            port = PACKAGED_AGENT_API_PORT

    if host.startswith(("http://", "https://")):
        parsed = urlparse(host)
        if parsed.port is None and port:
            base = f"{parsed.scheme}://{parsed.hostname}:{port}{parsed.path}".rstrip("/")
        else:
            base = host.rstrip("/")
        return force_http_url(base)

    return force_http_url(f"https://{host}:{port}")


def poke_decision_release(
    connection,
    release_seq: int,
    *,
    timeout: float = 1.5,
    async_spawn: bool = True,
) -> bool:
    """Best-effort short-timeout poke to ``/_logstash/decision-release/poke``.

    Runs off the request greenlet by default. Carries only ``release_seq``.
    A failed poke is logged at debug level and never raised, since the next
    agent check-in catches up.
    """
    import requests
    from Common.product_ca import agent_requests_verify

    base_url = resolve_agent_base_url(connection)
    headers = agent_auth_headers(connection)
    if not base_url or not headers:
        return False

    url = f"{base_url.rstrip('/')}/_logstash/decision-release/poke"
    payload = {"release_seq": int(release_seq)}
    verify = agent_requests_verify()

    def _send() -> bool:
        try:
            resp = requests.post(
                url,
                json=payload,
                headers=headers,
                timeout=timeout,
                verify=verify,
            )
            return resp.status_code < 400
        except Exception as exc:
            logger.debug("Decision release poke to %s failed (non-fatal): %s", url, exc)
            return False

    if async_spawn:
        threading.Thread(target=_send, daemon=True).start()
        return True
    return _send()

