#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""LSCL pipeline renderer for the hot-path decision layer (D-01, D-02, D-11, D-15, D-17)."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Mapping

from PipelineManager.decision_layer.contracts import SinkDefinition, SinkRegistry

_LOGSTASH_DIR = Path(__file__).resolve().parent / "logstash"
_SNAPSHOT_ROUTE_RB = _LOGSTASH_DIR / "snapshot_route.rb"
_ACTIONS_RB = _LOGSTASH_DIR / "actions.rb"

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_SAFE_ENGINE_ID_RE = re.compile(r"^[0-9a-f]{12}$")
_KEYSTORE_REF_RE = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*\}$")

_CREDENTIAL_FIELDS = frozenset(
    {
        "user",
        "password",
        "api_key",
        "cloud_auth",
        "access_key_id",
        "secret_access_key",
        "session_token",
        "ssl_keystore_password",
        "ssl_truststore_password",
    }
)


def compute_engine_id(
    snapshot_route_bytes: bytes | None = None,
    actions_bytes: bytes | None = None,
) -> str:
    """Return the canonical 12-hex engine_id for snapshot_route.rb + 0x00 + actions.rb."""
    snap = (
        _SNAPSHOT_ROUTE_RB.read_bytes()
        if snapshot_route_bytes is None
        else snapshot_route_bytes
    )
    act = _ACTIONS_RB.read_bytes() if actions_bytes is None else actions_bytes
    return hashlib.sha256(snap + b"\x00" + act).hexdigest()[:12]


def _escape_lscl(value: Any) -> str:
    """Escape a string value for safe double-quoted LSCL emission."""
    text = str(value)
    if "\n" in text or "\r" in text or "\x00" in text:
        raise ValueError(f"LSCL string value contains forbidden control character: {text!r}")
    # Logstash's config grammar reads \" as an escaped quote but has no escape for a backslash, so a
    # value ending in \ would swallow its closing quote and let the next value parse as config.
    # Escaping cannot be made safe; refuse both characters instead (review finding I12).
    if "\\" in text or '"' in text:
        raise ValueError(f"LSCL string value contains a forbidden character (backslash or double quote): {text!r}")
    return text


def _validate_safe_id(value: str, label: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID_RE.match(value):
        raise ValueError(f"Invalid {label} {value!r}: must match ^[A-Za-z0-9_.-]+$")
    return value


def _validate_keystore_ref(field_name: str, value: Any) -> str:
    if not isinstance(value, str) or not _KEYSTORE_REF_RE.match(value):
        raise ValueError(
            f"Credential field {field_name!r} must be a ${{KEY}} keystore reference, got {value!r}"
        )
    return _escape_lscl(value)


def _forbid_metadata_true(cfg: Mapping[str, Any], sink_id: str) -> None:
    if cfg.get("metadata") is True or str(cfg.get("metadata", "")).lower() == "true":
        raise ValueError(f"Output {sink_id!r} must not enable metadata => true")


def _validate_no_literal_credentials(cfg: Mapping[str, Any]) -> None:
    for key in _CREDENTIAL_FIELDS:
        if key in cfg and cfg[key] is not None:
            _validate_keystore_ref(key, cfg[key])


def _render_es_plugin(
    *,
    plugin_id: str,
    cfg: Mapping[str, Any],
    index_expr: str | None = None,
    data_stream_cfg: Mapping[str, str] | None = None,
    document_id_expr: str | None = None,
    default_prefix: str = "ES",
) -> list[str]:
    _forbid_metadata_true(cfg, plugin_id)
    _validate_no_literal_credentials(cfg)

    hosts_raw = cfg.get("hosts", ["https://127.0.0.1:9200"])
    if isinstance(hosts_raw, str):
        hosts = [hosts_raw]
    elif isinstance(hosts_raw, (list, tuple)) and hosts_raw:
        hosts = list(hosts_raw)
    else:
        raise ValueError(f"Sink {plugin_id!r} hosts must be a non-empty string or sequence")
    hosts_lscl = ", ".join(f'"{_escape_lscl(h)}"' for h in hosts)

    lines = [
        "    elasticsearch {",
        f'      id => "{_escape_lscl(plugin_id)}"',
        f"      hosts => [{hosts_lscl}]",
    ]

    auth_mode = str(cfg.get("auth_mode", "keystore")).strip().lower()
    if auth_mode != "none":
        if cfg.get("api_key") is not None:
            lines.append(f'      api_key => "{_validate_keystore_ref("api_key", cfg["api_key"])}"')
        elif cfg.get("cloud_auth") is not None:
            lines.append(
                f'      cloud_auth => "{_validate_keystore_ref("cloud_auth", cfg["cloud_auth"])}"'
            )
        else:
            user_ref = cfg.get("user", f"${{{default_prefix}_USER}}")
            pass_ref = cfg.get("password", f"${{{default_prefix}_PASSWORD}}")
            lines.append(f'      user => "{_validate_keystore_ref("user", user_ref)}"')
            lines.append(f'      password => "{_validate_keystore_ref("password", pass_ref)}"')

    if "ssl_enabled" in cfg:
        ssl_val = "true" if bool(cfg["ssl_enabled"]) else "false"
        lines.append(f"      ssl_enabled => {ssl_val}")
    if cfg.get("ssl_certificate_authorities"):
        cas = cfg["ssl_certificate_authorities"]
        if isinstance(cas, str):
            cas_list = [cas]
        else:
            cas_list = list(cas)
        cas_lscl = ", ".join(f'"{_escape_lscl(c)}"' for c in cas_list)
        lines.append(f"      ssl_certificate_authorities => [{cas_lscl}]")
    if cfg.get("ssl_verification_mode"):
        lines.append(
            f'      ssl_verification_mode => "{_escape_lscl(cfg["ssl_verification_mode"])}"'
        )

    if data_stream_cfg is not None:
        lines.append('      data_stream => "true"')
        lines.append(
            f'      data_stream_type => "{_escape_lscl(data_stream_cfg.get("type", "logs"))}"'
        )
        lines.append(
            f'      data_stream_dataset => "{_escape_lscl(data_stream_cfg.get("dataset", "decision_layer.holding"))}"'
        )
        lines.append(
            f'      data_stream_namespace => "{_escape_lscl(data_stream_cfg.get("namespace", "default"))}"'
        )
        lines.append("      data_stream_auto_routing => false")
        lines.append("      data_stream_sync_fields => false")
    else:
        lines.append('      data_stream => "false"')
        lines.append(f'      index => "{_escape_lscl(index_expr)}"')

    if document_id_expr is not None:
        lines.append(f'      document_id => "{_escape_lscl(document_id_expr)}"')

    lines.append('      action => "create"')
    lines.append("    }")
    return lines


def _render_s3_plugin(
    *,
    sink: SinkDefinition,
    plugin_id: str,
) -> list[str]:
    cfg = sink.config
    _forbid_metadata_true(cfg, sink.id)
    _validate_no_literal_credentials(cfg)

    bucket = cfg.get("bucket", f"{sink.id.replace('_', '-')}-archive")
    prefix_expr = f"%{{[@metadata][d][out][{sink.id}]}}"
    temp_dir = cfg.get("temporary_directory", f"/tmp/logstash-s3-{sink.id}")

    lines = [
        "    s3 {",
        f'      id => "{_escape_lscl(plugin_id)}"',
        f'      bucket => "{_escape_lscl(bucket)}"',
        f'      prefix => "{_escape_lscl(prefix_expr)}"',
        f'      temporary_directory => "{_escape_lscl(temp_dir)}"',
    ]

    auth_mode = str(cfg.get("auth_mode", "keystore")).strip().lower()
    if auth_mode != "iam":
        prefix_upper = sink.id.upper()
        ak_ref = cfg.get("access_key_id", f"${{{prefix_upper}_ACCESS_KEY_ID}}")
        sk_ref = cfg.get("secret_access_key", f"${{{prefix_upper}_SECRET_ACCESS_KEY}}")
        lines.append(f'      access_key_id => "{_validate_keystore_ref("access_key_id", ak_ref)}"')
        lines.append(
            f'      secret_access_key => "{_validate_keystore_ref("secret_access_key", sk_ref)}"'
        )

    if cfg.get("region"):
        lines.append(f'      region => "{_escape_lscl(cfg["region"])}"')
    if cfg.get("endpoint"):
        lines.append(f'      endpoint => "{_escape_lscl(cfg["endpoint"])}"')
    if cfg.get("additional_settings"):
        add_settings = cfg["additional_settings"]
        if not isinstance(add_settings, Mapping):
            raise ValueError(f"Sink {sink.id!r} additional_settings must be a mapping")
        lines.append("      additional_settings => {")
        for k, v in sorted(add_settings.items()):
            if isinstance(v, bool):
                v_repr = "true" if v else "false"
            elif isinstance(v, (int, float)):
                v_repr = str(v)
            else:
                v_repr = f'"{_escape_lscl(v)}"'
            lines.append(f'        "{_escape_lscl(k)}" => {v_repr}')
        lines.append("      }")

    if "validate_credentials_on_root_bucket" in cfg:
        val = "true" if bool(cfg["validate_credentials_on_root_bucket"]) else "false"
        lines.append(f"      validate_credentials_on_root_bucket => {val}")
    if "restore" in cfg:
        val = "true" if bool(cfg["restore"]) else "false"
        lines.append(f"      restore => {val}")
    if "time_file" in cfg:
        lines.append(f"      time_file => {float(cfg['time_file'])}")
    if "size_file" in cfg:
        lines.append(f"      size_file => {int(cfg['size_file'])}")

    if sink.vault:
        lines.append('      codec => line { format => "%{[@metadata][raw_event]}" }')
    else:
        lines.append('      codec => "json_lines"')

    lines.append("    }")
    return lines


def _render_file_override_plugin(
    *,
    plugin_id: str,
    file_path: str,
    vault: bool = False,
) -> list[str]:
    lines = [
        "    file {",
        f'      id => "{_escape_lscl(plugin_id)}"',
        f'      path => "{_escape_lscl(file_path)}"',
    ]
    if vault:
        lines.append('      codec => line { format => "%{[@metadata][raw_event]}" }')
    else:
        lines.append('      codec => "json_lines"')
    lines.append("    }")
    return lines


def render_decision_pipeline(
    input_block: str,
    sink_registry: SinkRegistry,
    bundles_root: str | Path,
    engine_id: str,
    pipeline_id: str,
    *,
    poll_ms: int = 250,
    holding_config: Mapping[str, Any] | None = None,
    output_overrides: Mapping[str, Mapping[str, Any] | str] | None = None,
) -> str:
    """Render a complete LSCL pipeline with snapshot_route.rb, actions.rb, sink outputs, holding, and backstop."""
    if not isinstance(input_block, str) or not input_block.strip():
        raise ValueError("input_block must be a non-empty LSCL string")
    if not isinstance(sink_registry, SinkRegistry):
        raise TypeError("sink_registry must be a SinkRegistry")
    if not isinstance(engine_id, str) or not _SAFE_ENGINE_ID_RE.match(engine_id):
        raise ValueError(f"engine_id must be 12 lowercase hex chars, got {engine_id!r}")
    _validate_safe_id(pipeline_id, "pipeline_id")
    if poll_ms <= 0:
        raise ValueError("poll_ms must be > 0")

    root_str = str(bundles_root).rstrip("/") or "/"
    root_esc = _escape_lscl(root_str)
    snapshot_path = f"{root_esc}/engine/{engine_id}/snapshot_route.rb"
    actions_path = f"{root_esc}/engine/{engine_id}/actions.rb"

    all_sinks = sink_registry.all_sinks()
    rendered_sinks: list[SinkDefinition] = []
    archive_sink_ids: list[str] = []

    for sid in sorted(all_sinks.keys()):
        sink = all_sinks[sid]
        if sink.provider == "azure" or sink.kind == "azure":
            raise ValueError(f"Object storage provider 'azure' is rejected under D-15 ({sid!r})")
        if sink.provider == "gcs":
            # D-15: reserved gcs never renders
            continue
        rendered_sinks.append(sink)
        if sink.is_archive:
            archive_sink_ids.append(sink.id)

    sinks_csv = ",".join(s.id for s in rendered_sinks)
    archive_sinks_csv = ",".join(archive_sink_ids)

    sink_conditions: list[str] = []
    for sink in rendered_sinks:
        if sink.kind == "elasticsearch":
            sink_conditions.append(
                f"[@metadata][d][out][{sink.id}] and ![@metadata][archive_only]"
            )
        elif sink.is_archive and sink.vault:
            sink_conditions.append(
                f"[@metadata][d][out][{sink.id}] and [@metadata][raw_event]"
            )
        elif sink.is_archive:
            sink_conditions.append(f"[@metadata][d][out][{sink.id}]")

    holding_cond = '[@metadata][d][flow] == "holding" and [@metadata][holding_doc_id]'
    if sink_conditions:
        joined = " or ".join(f"({c})" for c in sink_conditions)
        backstop_cond = f'[@metadata][d][flow] != "holding" and !({joined})'
    else:
        backstop_cond = '[@metadata][d][flow] != "holding"'
    # A held event whose id could not be computed must not reach the create-only holding output,
    # where an unset %{...} would become one literal id shared by every such event (finding I9).
    backstop_cond = f'({backstop_cond}) or ([@metadata][d][flow] == "holding" and ![@metadata][holding_doc_id])'

    # Input section
    stripped_input = input_block.strip()
    if re.match(r"^input\s*\{", stripped_input):
        input_section = stripped_input
    else:
        indented = "\n".join(f"  {line}" if line.strip() else "" for line in stripped_input.splitlines())
        input_section = f"input {{\n{indented}\n}}"

    # Filter section
    filter_lines = [
        "filter {",
        "  ruby {",
        '    id => "decision_layer_snapshot_route"',
        f'    path => "{snapshot_path}"',
        "    script_params => {",
        f'      "release_dir" => "{root_esc}"',
        f'      "pipeline_id" => "{_escape_lscl(pipeline_id)}"',
        f'      "engine_id" => "{engine_id}"',
        f'      "sinks" => "{_escape_lscl(sinks_csv)}"',
        f'      "poll_ms" => "{poll_ms}"',
        "    }",
        "  }",
        # Shadow rows are tagged and still run actions.rb: it skips drop and sampling for shadow
        # rows but always applies redaction, because a shadow row's event is still delivered to the
        # sinks it names (review finding I2).
        "  if [@metadata][d][shadow] {",
        "    mutate {",
        '      id => "decision_layer_shadow_tag"',
        '      add_tag => ["would_apply"]',
        "    }",
        "  }",
        "  ruby {",
        '    id => "decision_layer_actions"',
        f'    path => "{actions_path}"',
        "    script_params => {",
        f'      "archive_sinks" => "{_escape_lscl(archive_sinks_csv)}"',
        "    }",
        "  }",
        '  if [@metadata][d][flow] == "holding" {',
        "    ruby {",
        '      id => "decision_layer_holding_fields"',
        "      code => '",
        '        dl = event.get("[@metadata][decision_layer]")',
        "        if dl.is_a?(Hash)",
        '          event.set("[decision_layer][source_identity]", dl["source_identity"])',
        '          event.set("[decision_layer][fieldset_hash]", dl["fieldset_hash"])',
        '          event.set("[decision_layer][template_key]", dl["template_key"])',
        '          event.set("[decision_layer][release_seq]", dl["release_seq"])',
        "        end",
        "      '",
        "    }",
        "  }",
        f"  if {backstop_cond} {{",
        "    mutate {",
        '      id => "decision_layer_unrouted_tag"',
        '      add_tag => ["decision_layer_unrouted"]',
        "    }",
        "  }",
        "}",
    ]

    overrides = dict(output_overrides or {})
    h_cfg = dict(holding_config or {})
    h_ds_cfg = {
        "type": str(h_cfg.get("data_stream_type", "logs")),
        "dataset": str(h_cfg.get("data_stream_dataset", "decision_layer.holding")),
        "namespace": str(h_cfg.get("data_stream_namespace", "default")),
    }

    output_lines = ["output {"]

    for sink, cond in zip(rendered_sinks, sink_conditions):
        output_lines.append(f"  if {cond} {{")
        ov = overrides.get(sink.id)
        if ov is not None:
            if isinstance(ov, Mapping) and ov.get("type") == "file":
                output_lines.extend(
                    _render_file_override_plugin(
                        plugin_id=f"decision_layer_out_{sink.id}",
                        file_path=str(ov["path"]),
                        vault=sink.vault,
                    )
                )
            elif isinstance(ov, str):
                for line in ov.strip().splitlines():
                    output_lines.append(f"    {line}")
            else:
                raise ValueError(f"Unsupported output_override for {sink.id!r}")
        elif sink.kind == "elasticsearch":
            output_lines.extend(
                _render_es_plugin(
                    plugin_id=f"decision_layer_out_{sink.id}",
                    cfg=sink.config,
                    index_expr=f"%{{[@metadata][d][out][{sink.id}]}}",
                    default_prefix=sink.id.upper(),
                )
            )
        elif sink.is_archive:
            output_lines.extend(
                _render_s3_plugin(
                    sink=sink,
                    plugin_id=f"decision_layer_out_{sink.id}",
                )
            )
        output_lines.append("  }")

    # Holding branch
    output_lines.append(f"  if {holding_cond} {{")
    h_ov = overrides.get("holding")
    if h_ov is not None:
        if isinstance(h_ov, Mapping) and h_ov.get("type") == "file":
            output_lines.extend(
                _render_file_override_plugin(
                    plugin_id="decision_layer_out_holding",
                    file_path=str(h_ov["path"]),
                    vault=False,
                )
            )
        elif isinstance(h_ov, str):
            for line in h_ov.strip().splitlines():
                output_lines.append(f"    {line}")
        else:
            raise ValueError("Unsupported output_override for 'holding'")
    else:
        output_lines.extend(
            _render_es_plugin(
                plugin_id="decision_layer_out_holding",
                cfg=h_cfg,
                data_stream_cfg=h_ds_cfg,
                document_id_expr="%{[@metadata][holding_doc_id]}",
                default_prefix="HOLDING_ES",
            )
        )
    output_lines.append("  }")

    # Unrouted backstop branch (NO document_id!)
    output_lines.append(f"  if {backstop_cond} {{")
    b_ov = overrides.get("backstop", overrides.get("holding"))
    if b_ov is not None:
        if isinstance(b_ov, Mapping) and b_ov.get("type") == "file":
            output_lines.extend(
                _render_file_override_plugin(
                    plugin_id="decision_layer_out_backstop",
                    file_path=str(b_ov["path"]),
                    vault=False,
                )
            )
        elif isinstance(b_ov, str):
            for line in b_ov.strip().splitlines():
                output_lines.append(f"    {line}")
        else:
            raise ValueError("Unsupported output_override for 'backstop'")
    else:
        output_lines.extend(
            _render_es_plugin(
                plugin_id="decision_layer_out_backstop",
                cfg=h_cfg,
                data_stream_cfg=h_ds_cfg,
                document_id_expr=None,
                default_prefix="HOLDING_ES",
            )
        )
    output_lines.append("  }")

    output_lines.append("}")

    return "\n".join([input_section, "", *filter_lines, "", *output_lines, ""])
