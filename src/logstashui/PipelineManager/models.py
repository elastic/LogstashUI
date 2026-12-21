#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""PipelineManager data models: policies, connections, pipelines, and artifacts."""

from django.conf import settings
from django.db import models, transaction
from Common.encryption import encrypt_credential, decrypt_credential
from django.core.exceptions import ValidationError
from django.contrib.auth.hashers import make_password, check_password, identify_hasher
from django.utils import timezone
from datetime import timedelta
import hashlib
import re
import secrets
from Common import logstash_config_parse


class Policy(models.Model):
    """A Logstash Agent policy: settings, pipelines, and keystore for a role.

    ``policy_type``:

      PACKAGED — distro Logstash (system unit ``logstash``); one system seed.
      MANAGED  — agent-owned isolated Logstash tree(s); multi-instance.
      SIMULATE — simulation agents with isolated paths.
      EMBEDDED — Docker compose sim (no enroll).
      DEFAULT  — legacy alias for PACKAGED (pre-release DB rows).
    """

    class PolicyType(models.TextChoices):
        PACKAGED = 'PACKAGED', 'Packaged'
        MANAGED = 'MANAGED', 'Managed'
        SIMULATE = 'SIMULATE', 'Simulate'
        EMBEDDED = 'EMBEDDED', 'Embedded'
        # Legacy; prefer PACKAGED. Kept so unmigrated rows still validate.
        DEFAULT = 'DEFAULT', 'Default (legacy)'

    class LogstashSource(models.TextChoices):
        SYSTEM = 'SYSTEM', 'System Logstash'
        VERSION = 'VERSION', 'Pinned version (download)'

    name = models.CharField(
        max_length=100,
        unique=True,
        help_text="Policy name"
    )
    policy_type = models.CharField(
        max_length=20,
        choices=PolicyType.choices,
        default=PolicyType.PACKAGED,
        help_text="Agent role this policy targets"
    )
    is_system = models.BooleanField(
        default=False,
        help_text="System-seeded policy (restricted delete / structural edit)"
    )
    cloned_from = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name='clones',
        help_text="Source policy if this was cloned"
    )
    settings_path = models.CharField(
        max_length=255,
        default="/etc/logstash/",
        help_text="Path to Logstash settings directory"
    )
    logs_path = models.CharField(
        max_length=255,
        default="/var/log/logstash",
        help_text="Path to Logstash logs directory"
    )
    binary_path = models.CharField(
        max_length=255,
        default="/usr/share/logstash/bin",
        help_text="Path to Logstash binary directory"
    )
    data_path = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Path to Logstash data directory (optional; simulate derives from instance)"
    )
    agent_api_port = models.PositiveIntegerField(
        default=9500,
        help_text="Policy default agent FastAPI port (Packaged 9550 as-is; Managed 9550+N; Simulate/Embedded 9500+N or 9500)"
    )
    logstash_api_port = models.PositiveIntegerField(
        default=9560,
        help_text="Policy default Logstash HTTP API port (Packaged 9600 as-is; Managed 9700+N; Simulate/Embedded 9560+N or 9560)"
    )
    keystore_env_file = models.CharField(
        max_length=512,
        blank=True,
        default="/etc/default/logstash",
        help_text="Env file path where LOGSTASH_KEYSTORE_PASS is written for systemd"
    )
    logstash_source = models.CharField(
        max_length=20,
        choices=LogstashSource.choices,
        default=LogstashSource.SYSTEM,
        help_text="Where the simulate agent obtains the Logstash binary"
    )
    logstash_version = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text="Pinned Logstash version when logstash_source=VERSION (e.g. 9.4.3)"
    )
    logstash_download_dir = models.CharField(
        max_length=512,
        blank=True,
        default="/opt/logstash-agent/logstash-versions",
        help_text="Directory for auto-downloaded Logstash versions"
    )
    logstash_via_ui = models.BooleanField(
        default=False,
        help_text=(
            "Fetch the Logstash tarball from LogstashUI instead of "
            "artifacts.elastic.co. Only meaningful when logstash_source=VERSION "
            "on a MANAGED or SIMULATE policy."
        )
    )
    logstash_yml = models.TextField(
        help_text="Content of logstash.yml configuration file"
    )
    jvm_options = models.TextField(
        help_text="Content of jvm.options configuration file"
    )
    log4j2_properties = models.TextField(
        help_text="Content of log4j2.properties configuration file"
    )
    
    # Configuration file hashes (auto-computed on save)
    logstash_yml_hash = models.CharField(
        max_length=64,
        blank=True,
        editable=False,
        help_text="SHA256 hash of logstash.yml content"
    )
    jvm_options_hash = models.CharField(
        max_length=64,
        blank=True,
        editable=False,
        help_text="SHA256 hash of jvm.options content"
    )
    log4j2_properties_hash = models.CharField(
        max_length=64,
        blank=True,
        editable=False,
        help_text="SHA256 hash of log4j2.properties content"
    )

    # Keystore password (encrypted at rest)
    keystore_password = models.CharField(
        max_length=512,
        blank=True,
        null=True,
        help_text="Keystore password (encrypted at rest)"
    )
    keystore_password_hash = models.CharField(
        max_length=64,
        blank=True,
        editable=False,
        help_text="SHA256 hash of keystore password for change detection"
    )

    # Deployment tracking
    has_undeployed_changes = models.BooleanField(
        default=True,
        help_text="Indicates if there are changes that haven't been deployed"
    )
    current_revision_number = models.IntegerField(
        default=0,
        help_text="Current revision number of the policy"
    )
    last_deployed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp of the most recent successful deployment"
    )
    
    # Metadata
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        ordering = ['name']
        verbose_name = 'Policy'
        verbose_name_plural = 'Policies'
    
    def save(self, *args, **kwargs):
        """Compute config hashes, encrypt the keystore password, and persist.

        SHA-256 hashes of ``logstash_yml``, ``jvm_options``, and
        ``log4j2_properties`` are stored for agent change detection. A
        plaintext keystore password is hashed then Fernet-encrypted.
        """
        # Compute hashes from configuration file contents
        self.logstash_yml_hash = hashlib.sha256(self.logstash_yml.encode('utf-8')).hexdigest()
        self.jvm_options_hash = hashlib.sha256(self.jvm_options.encode('utf-8')).hexdigest()
        self.log4j2_properties_hash = hashlib.sha256(self.log4j2_properties.encode('utf-8')).hexdigest()

        # Encrypt keystore password and compute hash if provided as plaintext
        if self.keystore_password and not self._is_encrypted(self.keystore_password):
            self.keystore_password_hash = hashlib.sha256(
                self.keystore_password.encode('utf-8')
            ).hexdigest()
            self.keystore_password = encrypt_credential(self.keystore_password)
        elif not self.keystore_password:
            self.keystore_password_hash = ''

        super().save(*args, **kwargs)

    def _is_encrypted(self, value):
        """Return True when ``value`` is already a Fernet token (``gAAAAA`` prefix)."""
        return value and value.startswith('gAAAAA')

    def get_keystore_password(self):
        """Return the decrypted keystore password, or None if unset."""
        return decrypt_credential(self.keystore_password) if self.keystore_password else None

    @property
    def is_simulate_capable(self):
        """True when this policy can be used as a simulation target."""
        return self.policy_type in (self.PolicyType.SIMULATE, self.PolicyType.EMBEDDED)

    def __str__(self):
        return self.name


class Connection(models.Model):
    """A Logstash Agent row or a Centralized Pipeline Management ES connection.

    AGENT connections enroll via token, hold an ``ApiKey``, and attach to a
    ``Policy``. CENTRALIZED connections store Elasticsearch credentials
    (encrypted at rest) and have no agent check-in.
    """

    class ConnectionType(models.TextChoices):
        AGENT = 'AGENT', 'Logstash Agent'
        CENTRALIZED = 'CENTRALIZED', 'Centralized Pipeline Management'

    name = models.CharField(
        max_length=100,
        help_text="A friendly name for this connection"
    )
    connection_type = models.CharField(
        max_length=20,
        choices=ConnectionType.choices,
        help_text="Type of connection (Agent or Centralized)"
    )

    # Agent Connection Fields (optional)
    agent_id = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        unique=True,
        help_text="Unique agent ID for Agent connections"
    )
    host = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Hostname or IP address for Agent connection"
    )
    port = models.PositiveIntegerField(
        default=22,
        blank=True,
        null=True,
        help_text="Agent port (default: 22)"
    )
    username = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        help_text="Username for authentication"
    )
    password = models.CharField(
        max_length=512,
        blank=True,
        null=True,
        help_text="Password for authentication (leave empty if using key-based auth)"
    )
    ssh_key = models.TextField(
        blank=True,
        null=True,
        help_text="Private key (PEM format) for key-based authentication"
    )

    # Centralized Management Fields (optional)
    cloud_id = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Elastic Cloud ID for centralized management"
    )
    cloud_url = models.URLField(
        blank=True,
        null=True,
        help_text="Elastic Cloud URL (alternative to Cloud ID)"
    )
    es_hosts = models.JSONField(
        default=list,
        blank=True,
        help_text="Ordered Elasticsearch node URLs for CENTRALIZED URL-mode connections"
    )
    kibana_url = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Kibana origin; when blank, derived from the Cloud ID if one is set"
    )
    api_key = models.CharField(
        max_length=512,
        blank=True,
        null=True,
        help_text="API key for authentication (alternative to username/password)"
    )
    
    # Policy for Agent connections
    policy = models.ForeignKey(
        Policy,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name='connections',
        help_text="Policy to apply to this agent (only for AGENT connection type)"
    )

    # Metadata
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_check_in = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Last time the agent checked in with logstashui"
    )
    status_blob = models.JSONField(
        null=True,
        blank=True,
        help_text="JSON blob containing agent health status information"
    )
    is_active = models.BooleanField(default=True)
    restart_on_next_checkin = models.BooleanField(
        default=False,
        help_text="If true, instructs the agent to restart Logstash on its next check-in"
    )
    allow_self_signed_certs = models.BooleanField(
        default=True,
        help_text=(
            "Allow self-signed TLS certificates when connecting to Elasticsearch/Kibana. "
            "Defaults to True so existing connections keep working after migration."
        ),
    )
    desired_agent_version = models.CharField(
        max_length=20,
        blank=True,
        null=True,
        help_text="Desired LogstashAgent version for this connection (triggers upgrade on next check-in)"
    )

    # Simulate-instance fields (null for default / non-sim agents)
    instance_id = models.PositiveIntegerField(
        blank=True,
        null=True,
        help_text="Simulate instance number N (paths under /opt/logstash-agent/simulate-N)"
    )
    agent_api_port = models.PositiveIntegerField(
        blank=True,
        null=True,
        help_text="Agent FastAPI port for this connection (packaged 9550; managed 9550+N; simulate 9500+N; embedded 9500)"
    )
    logstash_api_port = models.PositiveIntegerField(
        blank=True,
        null=True,
        help_text="Logstash HTTP API port for this connection (packaged 9600; managed 9700+N; simulate 9560+N; embedded 9560)"
    )
    agent_inbound_key = models.CharField(
        max_length=512,
        blank=True,
        null=True,
        help_text="Encrypted key the UI presents to this agent's API (Authorization: ApiKey)"
    )
    logstash_version_resolved = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Logstash version reported by the agent (for sim target dropdown)"
    )
    last_selected_at = models.DateTimeField(
        blank=True,
        null=True,
        help_text="Last time this connection was selected as a sim target (sticky UX only)"
    )

    # Decision-layer release status fields
    decision_release_state = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text="Decision-layer release status reported by agent (live, pending, failed, no_release, accepted)"
    )
    decision_live_seq = models.PositiveBigIntegerField(
        blank=True,
        null=True,
        help_text="Highest release_seq reported live by Logstash on this agent"
    )
    decision_pending_seq = models.PositiveBigIntegerField(
        blank=True,
        null=True,
        help_text="Pending release_seq waiting for Logstash pipeline/engine update"
    )
    decision_failed_seq = models.PositiveBigIntegerField(
        blank=True,
        null=True,
        help_text="Failed release_seq refused by Logstash conformance/load check"
    )
    decision_release_error = models.TextField(
        blank=True,
        default="",
        help_text="Last decision-release status error reported by agent"
    )
    decision_signing_key_sha256 = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="SHA-256 hex of the Ed25519 signing key pinned by this agent"
    )
    decision_signing_key_mismatch = models.BooleanField(
        default=False,
        help_text="True when agent reported a pinned signing key differing from current DecisionReleaseState"
    )
    decision_signing_key_mismatch_message = models.TextField(
        blank=True,
        default="",
        help_text="Operator-facing guidance when decision signing key mismatches (requires re-enroll)"
    )
    decision_release_status = models.JSONField(
        default=dict,
        blank=True,
        help_text="Raw decision_release status payload from last agent check-in"
    )

    class Meta:
        ordering = ['name']
        verbose_name = 'Connection'
        verbose_name_plural = 'Connections'

    def __str__(self):
        return f"{self.name} ({self.get_connection_type_display()})"

    def clean(self):
        """Validate required fields for the connection type.

        AGENT rows need ``host``. CENTRALIZED rows need a Cloud ID or at
        least one ``es_hosts`` entry, plus either an API key or
        username/password.

        For *updates* (pk already set) the form may clear the credential
        fields on submission when the user didn't re-enter them.  In that
        case we fall back to the persisted DB row to confirm that credentials
        are still stored — the form's ``save()`` will restore the encrypted
        value before writing to the database.
        """
        if self.connection_type == self.ConnectionType.AGENT:
            if not self.host:
                raise ValidationError("Host is required for Agent connections")
            # Note: AGENT connections use ApiKey table (FK reference), so no ssh_key/username/password required here
        else:  # CENTRALIZED
            # Callers that still set only host/port get the same single node
            # the 0035 backfill produces. Remove with the host/port cleanup.
            if not self.cloud_id and not self.get_es_hosts() and self.host:
                self.es_hosts = [f"{self.host}:{self.port}" if self.port else self.host]
            if not (self.cloud_id or self.get_es_hosts()):
                raise ValidationError(
                    "Either a Cloud ID or at least one Elasticsearch node URL is required "
                    "for centralized connections"
                )
            if not (self.api_key or (self.username and self.password)):
                # Bug 2 fix: for partial PUT requests the form clears the credential
                # field that wasn't re-submitted.  If this is an existing row, check
                # the persisted record to see whether a credential is already stored;
                # if yes, validation passes and form.save() will restore it.
                has_stored_credential = False
                if self.pk:
                    try:
                        db = Connection.objects.get(pk=self.pk)
                        has_stored_credential = bool(
                            db.api_key or (db.username and db.password)
                        )
                    except Connection.DoesNotExist:
                        pass
                if not has_stored_credential:
                    raise ValidationError(
                        "Either API key or username/password is required for centralized connections"
                    )

    def save(self, *args, **kwargs):
        """Validate, encrypt credentials, and persist the connection.

        Encrypts ``password``, ``ssh_key``, and ``api_key`` when they are
        still plaintext (Fernet tokens start with ``gAAAAA``).
        """
        self.full_clean()

        # Keep host/port holding the first node so a downgrade to a build
        # without es_hosts still reaches Elasticsearch. Remove with the
        # cleanup migration that drops CENTRALIZED host/port.
        if self.connection_type == self.ConnectionType.CENTRALIZED:
            hosts = self.get_es_hosts()
            if hosts:
                self.host, self.port = _split_url_port(hosts[0])
            elif self.cloud_id:
                self.host, self.port = '', None

        # Encrypt sensitive fields before saving
        if self.password and not self._is_encrypted(self.password):
            self.password = encrypt_credential(self.password)
        if self.ssh_key and not self._is_encrypted(self.ssh_key):
            self.ssh_key = encrypt_credential(self.ssh_key)
        if self.api_key and not self._is_encrypted(self.api_key):
            self.api_key = encrypt_credential(self.api_key)
        if self.agent_inbound_key and not self._is_encrypted(self.agent_inbound_key):
            self.agent_inbound_key = encrypt_credential(self.agent_inbound_key)

        super().save(*args, **kwargs)

    def _is_encrypted(self, value):
        """Return True when ``value`` is already a Fernet token (``gAAAAA`` prefix)."""
        return value and value.startswith('gAAAAA')

    def get_password(self):
        """Return the decrypted password, or None if unset."""
        return decrypt_credential(self.password) if self.password else None

    def get_api_key(self):
        """Return the decrypted API key, or None if unset."""
        return decrypt_credential(self.api_key) if self.api_key else None

    def get_agent_inbound_key(self):
        """Return the decrypted agent inbound API key, or None if unset."""
        return decrypt_credential(self.agent_inbound_key) if self.agent_inbound_key else None

    def get_es_hosts(self):
        """Return the ordered Elasticsearch node URLs for this connection.

        Cloud ID connections return an empty list.

        Returns:
            List of URL strings, in the order the user supplied them.

        Examples:
            >>> Connection(es_hosts=["https://es1:9200", "https://es2:9200"]).get_es_hosts()
            ['https://es1:9200', 'https://es2:9200']
        """
        if self.cloud_id:
            return []
        return [h for h in (self.es_hosts or []) if isinstance(h, str) and h.strip()]


def _split_url_port(url):
    """Split a node URL into the legacy ``(host, port)`` pair.

    URLs with a path keep the whole URL in ``host`` because the legacy
    ``f"{host}:{port}"`` join would put the port after the path.

    Args:
        url: Node URL such as ``https://es1:9200``.

    Returns:
        ``(host, port)`` where ``port`` may be None.

    Examples:
        >>> _split_url_port("https://es1:9200")
        ('https://es1', 9200)
        >>> _split_url_port("https://es1:9200/proxy")
        ('https://es1:9200/proxy', None)
    """
    from urllib.parse import urlparse

    parsed = urlparse(url if '://' in url else f'//{url}')
    try:
        port = parsed.port
    except ValueError:
        return url, None
    if port is None or parsed.path.strip('/'):
        return url, None
    return url.rsplit(':', 1)[0], port


MANAGED_BY_CHOICES = [
    ('user', 'User'),
    ('snmp', 'SNMP'),
    ('library', 'Library'),
]


class Pipeline(models.Model):
    """A Logstash pipeline configuration belonging to a policy.

    Names are unique within a policy and may be reused across policies.
    ``managed_by`` distinguishes user-authored pipelines from SNMP/library
    ones; only user pipelines enter policy revisions.
    """
    #: Fields stored per pipeline in a policy revision snapshot.
    SNAPSHOT_FIELDS = (
        'name', 'description', 'lscl', 'no_input', 'non_reloadable',
        'pipeline_workers', 'pipeline_batch_size', 'pipeline_batch_delay',
        'queue_type', 'queue_max_bytes', 'queue_checkpoint_writes',
    )
    #: Snapshot fields ``policies_diff`` compares besides ``name``. Older
    #: snapshots without a field are compared only on the fields they have.
    DIFF_FIELDS = (
        'lscl', 'pipeline_workers', 'pipeline_batch_size', 'pipeline_batch_delay',
        'queue_type', 'queue_max_bytes', 'queue_checkpoint_writes',
    )

    policy = models.ForeignKey(
        Policy,
        on_delete=models.CASCADE,
        related_name='pipelines',
        help_text="Policy this pipeline belongs to"
    )
    name = models.CharField(
        max_length=100,
        help_text="Pipeline name (unique within policy)"
    )
    managed_by = models.CharField(
        max_length=20,
        choices=MANAGED_BY_CHOICES,
        default='user',
        help_text="Which subsystem owns this pipeline (user, snmp, library)"
    )
    description = models.TextField(
        blank=True,
        null=True,
        help_text="Description of the pipeline"
    )
    lscl = models.TextField(
        help_text="Logstash Configuration Language (pipeline configuration)"
    )
    lscl_hash = models.CharField(
        max_length=64,
        blank=True,
        null=True,
        help_text="Hash of the LSCL content for change detection"
    )
    pipeline_hash = models.CharField(
        max_length=64,
        blank=True,
        editable=False,
        help_text="SHA256 hash of pipeline name + lscl + all settings, for agent change detection"
    )
    last_updated = models.DateTimeField(auto_now=True)

    revision_number = models.IntegerField(
        help_text="Revision number for this deployment",
        default=0
    )
    
    # Pipeline Settings
    pipeline_workers = models.IntegerField(
        default=1,
        help_text="Number of worker threads for pipeline execution"
    )
    pipeline_batch_size = models.IntegerField(
        default=128,
        help_text="Maximum number of events per batch"
    )
    pipeline_batch_delay = models.IntegerField(
        default=50,
        help_text="Batch delay in milliseconds"
    )
    queue_type = models.CharField(
        max_length=20,
        default='memory',
        help_text="Queue type (memory or persisted)"
    )
    queue_max_bytes = models.CharField(
        max_length=20,
        default='1gb',
        help_text="Maximum queue size (e.g., 1gb, 512mb)"
    )
    queue_checkpoint_writes = models.IntegerField(
        default=1024,
        help_text="Number of writes before checkpoint (for persisted queue)"
    )

    # Pipeline analysis flags (auto-computed on save)
    no_input = models.BooleanField(
        default=False,
        help_text="True if the pipeline's input block contains no plugins"
    )
    non_reloadable = models.BooleanField(
        default=False,
        help_text="True if the pipeline contains a stdin input plugin (prevents hot-reload)"
    )

    class Meta:
        ordering = ['policy', 'name']
        verbose_name = 'Pipeline'
        verbose_name_plural = 'Pipelines'
        constraints = [
            models.UniqueConstraint(
                fields=['policy', 'name'],
                name='unique_pipeline_per_policy'
            )
        ]

    def save(self, *args, **kwargs):
        """Recompute ``pipeline_hash`` and analysis flags, then persist.

        ``pipeline_hash`` is SHA-256 of name, LSCL, and all pipeline settings.
        ``no_input`` and ``non_reloadable`` are derived from the parsed LSCL;
        a parse failure leaves existing flags unchanged.
        """
        hash_input = (
            f"{self.name}{self.lscl}{self.pipeline_workers}{self.pipeline_batch_size}"
            f"{self.pipeline_batch_delay}{self.queue_type}{self.queue_max_bytes}"
            f"{self.queue_checkpoint_writes}"
        )
        self.pipeline_hash = hashlib.sha256(hash_input.encode('utf-8')).hexdigest()

        # Compute analysis flags from parsed pipeline
        try:
            import json as _json
            components = _json.loads(logstash_config_parse.logstash_config_to_components(self.lscl))
            inputs = components.get("input", [])

            self.no_input = len(inputs) == 0

            def _has_stdin(plugins):
                for plugin in plugins:
                    if plugin.get("plugin") == "stdin":
                        return True
                    nested = plugin.get("config", {}).get("plugins", [])
                    if nested and _has_stdin(nested):
                        return True
                return False

            self.non_reloadable = _has_stdin(inputs)
        except Exception:
            # Parsing failure — leave existing flags unchanged
            pass

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.policy.name} - {self.name}"


class Keystore(models.Model):
    """An encrypted key-value entry in a policy's Logstash keystore.

    Key names are unique within a policy and may be reused across policies.
    ``kv_hash`` is SHA-256 of plaintext ``key_name`` + ``key_value``.
    """
    policy = models.ForeignKey(
        Policy,
        on_delete=models.CASCADE,
        related_name='keystore_entries',
        help_text="Policy this keystore entry belongs to"
    )
    key_name = models.CharField(
        max_length=100,
        help_text="Key name (unique within policy)"
    )
    key_value = models.CharField(
        max_length=512,
        help_text="Encrypted key value"
    )
    managed_by = models.CharField(
        max_length=20,
        choices=MANAGED_BY_CHOICES,
        default='user',
        help_text="Which subsystem owns this keystore entry (user, snmp, library)"
    )
    kv_hash = models.CharField(
        max_length=64,
        blank=True,
        editable=False,
        help_text="SHA256 hash of key_name + key_value for change detection"
    )
    last_updated = models.DateTimeField(auto_now=True)

    revision_number = models.IntegerField(
        help_text="Revision number for this deployment",
        default=0
    )

    class Meta:
        ordering = ['policy', 'key_name']
        verbose_name = 'Keystore Entry'
        verbose_name_plural = 'Keystore Entries'
        constraints = [
            models.UniqueConstraint(
                fields=['policy', 'key_name'],
                name='unique_key_per_policy'
            )
        ]
    
    def save(self, *args, **kwargs):
        """Encrypt ``key_value`` and recompute ``kv_hash`` from plaintext.

        Hashing happens before encryption so the same key-value pair always
        yields the same hash. An already-encrypted value cannot be rehashed
        from plaintext; the existing hash is kept, or a hash of the
        ciphertext is stored if none exists.
        """
        # Compute hash from plaintext key_name + key_value BEFORE encryption
        # This ensures the hash is consistent for the same key-value pair
        if self.key_value and not self._is_encrypted(self.key_value):
            # Hash the plaintext value
            combined = f"{self.key_name}{self.key_value}"
            self.kv_hash = hashlib.sha256(combined.encode('utf-8')).hexdigest()
            # Then encrypt
            self.key_value = encrypt_credential(self.key_value)
        else:
            # If already encrypted, we can't recompute the hash from plaintext
            # Keep existing hash or compute from encrypted value (not ideal but necessary)
            if not self.kv_hash:
                combined = f"{self.key_name}{self.key_value}"
                self.kv_hash = hashlib.sha256(combined.encode('utf-8')).hexdigest()
        
        super().save(*args, **kwargs)
    
    def __str__(self):
        return f"{self.policy.name} - {self.key_name}"
    
    def _is_encrypted(self, value):
        """Return True when ``value`` is already a Fernet token (``gAAAAA`` prefix)."""
        return value and value.startswith('gAAAAA')
    
    def get_key_value(self):
        """Return the decrypted key value, or None if unset."""
        return decrypt_credential(self.key_value) if self.key_value else None


class Revision(models.Model):
    """A deployed snapshot of a policy.

    Each revision stores the complete policy state at deploy time (config
    files, user pipelines, user keystore entries). SNMP artifacts are never
    recorded here.
    """
    revision_number = models.IntegerField(
        help_text="Revision number for this deployment"
    )
    policy = models.ForeignKey(
        Policy,
        on_delete=models.CASCADE,
        related_name='revisions',
        help_text="Policy this revision belongs to"
    )
    snapshot_json = models.JSONField(
        help_text="Complete serialized state including config files, pipelines, and keystore entries"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.CharField(
        max_length=150,
        help_text="Username of the user who created this revision"
    )
    
    class Meta:
        ordering = ['-revision_number', '-created_at']
        verbose_name = 'Revision'
        verbose_name_plural = 'Revisions'
        constraints = [
            models.UniqueConstraint(
                fields=['policy', 'revision_number'],
                name='unique_revision_per_policy'
            )
        ]
    
    def __str__(self):
        return f"{self.policy.name} - Revision {self.revision_number}"


class EnrollmentToken(models.Model):
    """An enrollment token used during initial agent enrollment.

    Each token belongs to a specific policy. The agent presents a base64
    JSON payload containing this token's raw value.
    """
    policy = models.ForeignKey(
        Policy,
        on_delete=models.CASCADE,
        related_name='enrollment_tokens',
        help_text="Policy this enrollment token is associated with"
    )
    name = models.CharField(
        max_length=100,
        default="default",
        help_text="Name for this enrollment token"
    )
    token = models.CharField(
        max_length=512,
        help_text="Enrollment token string"
    )
    
    class Meta:
        ordering = ['policy', 'name']
        verbose_name = 'Enrollment Token'
        verbose_name_plural = 'Enrollment Tokens'
        constraints = [
            models.UniqueConstraint(
                fields=['policy', 'name'],
                name='unique_token_name_per_policy'
            )
        ]
    
    def __str__(self):
        return f"{self.policy.name} - {self.name}"


#: Namespace marker on admin API tokens. Agent keys carry no prefix, so the
#: token middleware can tell the two apart from the header alone.
API_TOKEN_SCHEME = 'lsui'


class ApiKey(models.Model):
    """A hashed bearer credential. Two flavours share this table.

    * **Agent keys** — issued at enrollment, scoped to a ``connection``. The
      agent sends ``connection_id`` in the request body, so the row is found
      before the hash is ever checked and no lookup column is needed. These
      rows have ``prefix=None``.
    * **Admin API tokens** — issued from Management, scoped to a ``user``, and
      presented as ``Authorization: ApiKey lsui_<prefix>_<secret>``. Here the
      header is the *only* identifier, so ``prefix`` is stored unhashed and
      indexed; without it, resolving a token would mean a PBKDF2 comparison
      against every row in the table on every request.

    Exactly one of ``connection`` / ``user`` is set.
    """
    connection = models.ForeignKey(
        Connection,
        on_delete=models.CASCADE,
        related_name='api_keys',
        null=True,
        blank=True,
        help_text="Connection this API key belongs to (agent keys only)"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='api_tokens',
        null=True,
        blank=True,
        help_text="User this API token acts as (admin tokens only)"
    )
    name = models.CharField(
        max_length=100,
        blank=True,
        default='',
        help_text="Human-readable label for this token"
    )
    prefix = models.CharField(
        max_length=12,
        null=True,
        blank=True,
        unique=True,
        db_index=True,
        help_text="Unhashed lookup key for admin tokens; null for agent keys"
    )
    api_key = models.CharField(
        max_length=512,
        help_text="Hashed API key for agent authentication"
    )
    created_at = models.DateTimeField(null=True, blank=True, auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'API Key'
        verbose_name_plural = 'API Keys'

    def __str__(self):
        if self.connection_id:
            return f"{self.connection.name} - API Key"
        return f"{self.name or 'unnamed'} - API Token"

    def clean(self):
        """Require exactly one of ``connection`` or ``user``.

        Not a DB CheckConstraint: constraint enforcement is uneven across the
        MySQL 8.0 floor, and this is only ever violated by our own code.
        """
        if bool(self.connection_id) == bool(self.user_id):
            raise ValidationError(
                "An ApiKey must belong to exactly one of connection or user."
            )

    def save(self, *args, **kwargs):
        """Persist the key, hashing ``api_key`` only when it is still plaintext.

        Renaming or revoking re-saves the row. Re-running ``make_password`` on a
        stored hash would silently invalidate the credential, so hashing is
        guarded by ``_is_hashed``.
        """
        if self.api_key and not self._is_hashed(self.api_key):
            self.api_key = (
                self._key_digest(self.api_key)
                if bool(self.connection_id) != bool(self.user_id)
                else make_password(self.api_key)
            )
        super().save(*args, **kwargs)

    @staticmethod
    def _is_hashed(value):
        if re.fullmatch(r'(agent|api)_sha256\$[0-9a-f]{64}', value):
            return True
        try:
            identify_hasher(value)
        except ValueError:
            return False
        return True

    def _key_digest(self, raw_api_key):
        """Hash a generated secret using its owner-specific storage prefix."""
        # Agent enrollment and API token issuance generate 256-bit secrets.
        # A fast digest avoids blocking gevent on PBKDF2 for every request.
        prefix = 'agent_sha256$' if self.connection_id else 'api_sha256$'
        return prefix + hashlib.sha256(raw_api_key.encode('utf-8')).hexdigest()

    def verify_api_key(self, raw_api_key):
        """Verify a generated key, upgrading legacy hashes after successful auth.

        Args:
            raw_api_key: Plaintext secret from the ``Authorization`` header.
        """
        if not isinstance(raw_api_key, str) or not raw_api_key:
            return False
        has_owner = bool(self.connection_id) != bool(self.user_id)
        if self.api_key.startswith(('agent_sha256$', 'api_sha256$')):
            return has_owner and secrets.compare_digest(
                self._key_digest(raw_api_key), self.api_key
            )
        valid = check_password(raw_api_key, self.api_key)
        if valid and has_owner and self.pk:
            digest = self._key_digest(raw_api_key)
            # Do not overwrite a key rotated while verification was in flight.
            updated = type(self).objects.filter(pk=self.pk, api_key=self.api_key).update(
                api_key=digest
            )
            if updated:
                self.api_key = digest
        return valid

    # -- admin API tokens ---------------------------------------------------

    @classmethod
    def issue_for_user(cls, user, name='', expires_at=None):
        """Mint an admin API token.

        The raw token is the only time the secret exists in plaintext — it is
        not recoverable afterwards. The prefix is ``token_hex`` (no ``_``) so
        ``split('_', 2)`` on the wire format is unambiguous.

        Args:
            user: Owner the token will act as.
            name: Human-readable label.
            expires_at: Optional expiry; ``None`` means no expiry.

        Returns:
            ``(instance, raw_token)`` where ``raw_token`` is
            ``lsui_<prefix>_<secret>``.
        """
        # token_hex, not token_urlsafe: the prefix must contain no '_' so that
        # split('_', 2) on the wire format is unambiguous.
        prefix = secrets.token_hex(6)
        secret = secrets.token_urlsafe(32)
        token = cls(
            user=user,
            name=name,
            prefix=prefix,
            api_key=secret,
            expires_at=expires_at,
        )
        token.full_clean(exclude=['api_key'], validate_unique=False)
        token.save()
        return token, f"{API_TOKEN_SCHEME}_{prefix}_{secret}"

    @staticmethod
    def parse_token(raw):
        """Split a wire-format token into ``(prefix, secret)``.

        Returns ``(None, None)`` for anything that is not an admin token,
        including agent keys, which carry no scheme marker.

        Args:
            raw: Header value after the ``ApiKey `` scheme, or the full token.

        Returns:
            ``(prefix, secret)`` for ``lsui_<prefix>_<secret>``;
            ``(None, None)`` otherwise.
        """
        parts = (raw or '').split('_', 2)
        if len(parts) != 3 or parts[0] != API_TOKEN_SCHEME:
            return None, None
        if not parts[1] or not parts[2]:
            return None, None
        return parts[1], parts[2]

    @property
    def masked(self):
        """Return the display form for the token list — prefix only, never the secret."""
        return f"{API_TOKEN_SCHEME}_{self.prefix}_…" if self.prefix else ''

    @property
    def is_expired(self):
        """True when ``expires_at`` is set and in the past."""
        return self.expires_at is not None and self.expires_at <= timezone.now()

    @property
    def is_active(self):
        """True when the token is neither revoked nor expired."""
        return self.revoked_at is None and not self.is_expired


#: Release tarballs LogstashUI is willing to cache and serve. Anchored, and with
#: no path separators in any branch, so a filename that matches can never escape
#: the cache directory.
ARTIFACT_FILENAME_RE = re.compile(
    r'^logstash-(?P<version>[0-9][0-9A-Za-z.+-]{0,31})'
    r'-(?P<platform>linux|darwin|windows)'
    r'-(?P<arch>x86_64|aarch64)'
    r'\.tar\.gz(?P<checksum>\.sha512)?$'
)

#: Checksum sidecars are a few dozen bytes. Serving one must not consume a slot
#: in the download semaphore, or a burst of them starves real transfers.
SMALL_FILE_BYTES = 1024 * 1024


def parse_artifact_filename(filename):
    """Validate a requested artifact filename against ``ARTIFACT_FILENAME_RE``.

    Args:
        filename: Requested ``.tar.gz`` or ``.tar.gz.sha512`` basename.

    Returns:
        ``(tarball_name, version, arch, is_checksum)``, where ``tarball_name``
        is the ``.tar.gz`` even when the checksum sidecar was requested — both
        files belong to one ``LogstashArtifact`` row and one upstream fetch.
        ``None`` for anything unrecognized, which callers answer with 404.
    """
    match = ARTIFACT_FILENAME_RE.match(filename or '')
    if match is None:
        return None
    is_checksum = bool(match.group('checksum'))
    tarball = filename[:-len('.sha512')] if is_checksum else filename
    arch = f"{match.group('platform')}-{match.group('arch')}"
    return tarball, match.group('version'), arch, is_checksum


class LogstashArtifact(models.Model):
    """A Logstash release tarball cached locally and served to agents.

    One row covers the ``.tar.gz`` and its ``.sha512`` sidecar; a request for
    either resolves here and a single fetch pulls both.

    The status field doubles as the cross-process lock. LogstashUI has no shared
    cache backend (no ``CACHES`` in settings, so Django falls back to per-process
    LocMemCache), and gunicorn runs 2+ worker processes, so an in-memory lock
    cannot prevent two workers starting the same 450 MB download. A conditional
    UPDATE on this row can — see ``claim_for_fetch()``.
    """

    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        FETCHING = 'FETCHING', 'Downloading'
        READY = 'READY', 'Ready'
        FAILED = 'FAILED', 'Failed'
        IMPORTING = 'IMPORTING', 'Verifying import'

    #: A claim whose heartbeat is older than this is assumed dead and may be
    #: taken over. Fetch greenlets die with their gunicorn worker, so on any
    #: restart mid-download this is the recovery path, not an edge case.
    STALE_CLAIM_SECONDS = 120

    filename = models.CharField(
        max_length=255,
        unique=True,
        help_text="Tarball filename, e.g. logstash-9.4.3-linux-x86_64.tar.gz"
    )
    version = models.CharField(
        max_length=32,
        db_index=True,
        help_text="Logstash version, e.g. 9.4.3"
    )
    arch = models.CharField(
        max_length=32,
        help_text="Platform and architecture, e.g. linux-x86_64"
    )
    source_url = models.CharField(
        max_length=512,
        blank=True,
        default="",
        help_text="Explicit upstream URL. Blank derives one from the base URL setting."
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    size_bytes = models.BigIntegerField(
        null=True,
        blank=True,
        help_text="Total size, from the upstream Content-Length or the file on disk"
    )
    bytes_downloaded = models.BigIntegerField(
        default=0,
        help_text="Progress counter, written on a time floor rather than per chunk"
    )
    sha512 = models.CharField(
        max_length=128,
        blank=True,
        default="",
        help_text="Verified SHA-512 of the published tarball"
    )
    error = models.TextField(
        blank=True,
        default="",
        help_text="Why the last fetch failed"
    )
    claimed_at = models.DateTimeField(null=True, blank=True)
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    serve_count = models.PositiveIntegerField(
        default=0,
        help_text=(
            "Fresh tarball downloads by agents. Checksum fetches and resumed "
            "range requests hit the same row but are not counted"
        )
    )
    last_served_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the tarball was last downloaded in full"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'logstash_artifact'
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.filename} ({self.status})"

    @property
    def checksum_filename(self):
        """Return the ``.sha512`` sidecar basename for this tarball."""
        return f"{self.filename}.sha512"

    @property
    def percent(self):
        """Whole-percent progress, or None when the total is not yet known."""
        if not self.size_bytes:
            return None
        return min(100, int(self.bytes_downloaded * 100 / self.size_bytes))

    def resolve_source_url(self, base_url):
        """Return the upstream URL for the tarball.

        An explicit ``source_url`` wins over ``base_url`` + filename.

        Args:
            base_url: Operator-configured artifact host (or Elastic default).
        """
        if self.source_url:
            return self.source_url
        return f"{base_url.rstrip('/')}/{self.filename}"

    @classmethod
    def claim_for_fetch(cls, pk, *, now=None):
        """Atomically take ownership of a download.

        A single conditional UPDATE is the whole mechanism. It is race-free on
        every supported engine: PostgreSQL re-evaluates the WHERE clause after
        taking the row lock, InnoDB does a current read so the loser sees the
        winner's committed FETCHING, and SQLite has one global writer. Exactly
        one caller comes back with a rowcount of 1.

        A FETCHING row whose heartbeat has gone stale is also claimable, which
        is how a download orphaned by a worker restart gets picked back up.

        Args:
            pk: ``LogstashArtifact`` primary key.
            now: Claim timestamp; defaults to ``timezone.now()``.

        Returns:
            True if this caller won the claim.
        """
        now = now or timezone.now()
        stale_before = now - timedelta(seconds=cls.STALE_CLAIM_SECONDS)
        updated = cls.objects.filter(pk=pk).filter(
            models.Q(status__in=[cls.Status.PENDING, cls.Status.FAILED])
            | models.Q(status=cls.Status.FETCHING, heartbeat_at__lt=stale_before)
            | models.Q(status=cls.Status.FETCHING, heartbeat_at__isnull=True)
        ).update(
            status=cls.Status.FETCHING,
            claimed_at=now,
            heartbeat_at=now,
            bytes_downloaded=0,
            error='',
        )
        return updated == 1

    @classmethod
    def release_claim(cls, pk):
        """Hand a claim back without failing it, for the over-capacity path.

        Args:
            pk: ``LogstashArtifact`` primary key.

        Returns:
            Number of rows updated (0 or 1).
        """
        return cls.objects.filter(pk=pk, status=cls.Status.FETCHING).update(
            status=cls.Status.PENDING,
            claimed_at=None,
            heartbeat_at=None,
        )

    @classmethod
    def active_fetch_count(cls, *, now=None):
        """Count fetches genuinely in flight, ignoring rows abandoned by dead workers.

        Args:
            now: Clock for the stale-heartbeat cutoff; defaults to ``timezone.now()``.
        """
        now = now or timezone.now()
        stale_before = now - timedelta(seconds=cls.STALE_CLAIM_SECONDS)
        return cls.objects.filter(
            status=cls.Status.FETCHING,
            heartbeat_at__gte=stale_before,
        ).count()


class SimulationResult(models.Model):
    """One event a simulation pipeline posted back, waiting to be read.

    The simulate agent posts results to whichever gunicorn worker takes the
    request, and the reader (the editor's poll or a synchronous API call) may
    be on another worker. The database is the only state they share, so
    results are queued here rather than in process memory. Rows are deleted
    when read, and unread rows are pruned after ``MAX_AGE_SECONDS``.

    Examples:
        >>> SimulationResult.add({'run_id': 'r1', 'message': 'hi'})
        True
        >>> SimulationResult.take(['r1'])
        {'r1': [{'run_id': 'r1', 'message': 'hi'}]}
    """

    #: Unread results older than this are dropped; no reader waits this long.
    MAX_AGE_SECONDS = 600
    #: Results queued per run beyond this are refused.
    MAX_PER_RUN = 1000

    run_id = models.CharField(max_length=64, db_index=True)
    payload = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = 'simulation_result'
        ordering = ['id']

    def __str__(self):
        return f"{self.run_id} #{self.pk}"

    @classmethod
    def add(cls, event):
        """Queue one posted event and prune results nobody read.

        Args:
            event: Decoded event JSON; ``run_id`` identifies its run.

        Returns:
            bool: False when the run already has ``MAX_PER_RUN`` queued results
            and the event was not stored.
        """
        run_id = str(event.get('run_id') or '')[:64]
        if cls.objects.filter(run_id=run_id).count() >= cls.MAX_PER_RUN:
            return False
        cls.objects.create(run_id=run_id, payload=event)
        cutoff = timezone.now() - timedelta(seconds=cls.MAX_AGE_SECONDS)
        cls.objects.filter(created_at__lt=cutoff).delete()
        return True

    @classmethod
    def take(cls, run_ids):
        """Remove and return queued results for ``run_ids``, oldest first.

        Args:
            run_ids: Run identifiers to collect.

        Returns:
            dict: ``{run_id: [event, ...]}`` for every requested run id.
        """
        collected = {run_id: [] for run_id in run_ids}
        with transaction.atomic():
            rows = list(
                cls.objects.select_for_update()
                .filter(run_id__in=list(collected))
                .values_list('id', 'run_id', 'payload')
            )
            if rows:
                cls.objects.filter(id__in=[row[0] for row in rows]).delete()
        for _id, run_id, payload in rows:
            collected[run_id].append(payload)
        return collected


class DecisionReleaseState(models.Model):
    """Singleton state for signed decision-layer release bundles (SEC-01).

    Holds the Ed25519 signing keypair (private key Fernet-encrypted at rest
    with ``encrypt_credential``) and the monotonic ``current_release_seq``
    allocated via conditional UPDATE so concurrent publishes never reuse or
    lower a sequence number.
    """

    encrypted_private_key = models.TextField(
        help_text="Fernet-encrypted Ed25519 private key PEM (never stored in the clear)"
    )
    public_key = models.TextField(
        help_text="Ed25519 public key PEM (SubjectPublicKeyInfo)"
    )
    public_key_sha256 = models.CharField(
        max_length=64,
        help_text="Lowercase hex SHA-256 of public_key UTF-8 bytes"
    )
    current_release_seq = models.PositiveBigIntegerField(
        default=0,
        help_text="Monotonically increasing release sequence counter"
    )
    current_digest8 = models.CharField(
        max_length=8,
        blank=True,
        default="",
        help_text="First 8 hex chars of the latest manifest SHA-256"
    )
    current_engine_id = models.CharField(
        max_length=12,
        blank=True,
        default="",
        help_text="12-hex engine_id of the latest published release"
    )
    current_sink_ids = models.JSONField(
        default=list,
        blank=True,
        help_text="Sorted sink_ids required by the latest published release"
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'decision_release_state'
        verbose_name = 'Decision Release State'

    def __str__(self):
        return f"DecisionReleaseState(seq={self.current_release_seq}, key={self.public_key_sha256[:12]})"


class DecisionRelease(models.Model):
    """Immutable record of a published and signed decision-layer release archive."""

    release_seq = models.PositiveBigIntegerField(
        unique=True,
        db_index=True,
        help_text="Strictly increasing sequence number for this release"
    )
    digest8 = models.CharField(
        max_length=8,
        db_index=True,
        help_text="First 8 hex chars of manifest.json SHA-256"
    )
    engine_id = models.CharField(
        max_length=12,
        help_text="12-hex engine_id (snapshot_route.rb + 0x00 + actions.rb)"
    )
    sink_ids = models.JSONField(
        default=list,
        blank=True,
        help_text="Sorted sink_ids declared by manifest.json"
    )
    archive_filename = models.CharField(
        max_length=255,
        help_text="Filename of the signed .tar.gz archive in the release store"
    )
    archive_sha256 = models.CharField(
        max_length=64,
        help_text="SHA-256 hex digest of the .tar.gz archive"
    )
    archive_size_bytes = models.PositiveBigIntegerField(
        default=0,
        help_text="Byte size of the .tar.gz archive"
    )
    manifest_sha256 = models.CharField(
        max_length=64,
        help_text="Full SHA-256 hex digest of manifest.json bytes"
    )
    rollback_from_seq = models.PositiveBigIntegerField(
        null=True,
        blank=True,
        help_text="If published by rolling back, the historical release_seq whose files were re-signed"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'decision_release'
        ordering = ['-release_seq']
        verbose_name = 'Decision Release'
        verbose_name_plural = 'Decision Releases'

    def __str__(self):
        return f"release_{self.release_seq}_{self.digest8}"

