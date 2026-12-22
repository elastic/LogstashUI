#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""R10 template-widening lifecycle, intra-window event deduplication, and v1 pinning (D-04, D-15)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence, Iterable

from PipelineManager.decision_layer.drain_engine import validate_non_empty_tokens


@dataclass(frozen=True)
class TemplateVersionState:
    template_key: str
    active_version: int
    active_tokens: tuple[str, ...]
    latest_version: int
    latest_tokens: tuple[str, ...]
    pending_version: int | None = None
    pending_tokens: tuple[str, ...] | None = None
    pending_reasons: tuple[str, ...] = ()

    @property
    def awaiting_approval(self) -> bool:
        return self.pending_version is not None


@dataclass(frozen=True)
class WideningDecision:
    fingerprint_base: str
    template_key: str
    window_id: str
    old_version: int
    new_version: int
    active_version: int
    pending_version: int | None
    auto_carried: bool
    reasons: tuple[str, ...]


class WideningTracker:
    """Track id@v1 -> id@v2 lineage, deduplicate R10 intra-window events, and gate risky widenings."""

    def __init__(
        self,
        *,
        max_wildcard_ratio: float = 0.5,
        max_wildcard_delta: float = 0.25,
        param_str: str = "<*>",
    ) -> None:
        if not (0.0 <= max_wildcard_ratio <= 1.0):
            raise ValueError("max_wildcard_ratio must be in [0.0, 1.0]")
        if not (0.0 <= max_wildcard_delta <= 1.0):
            raise ValueError("max_wildcard_delta must be in [0.0, 1.0]")
        self.max_wildcard_ratio = max_wildcard_ratio
        self.max_wildcard_delta = max_wildcard_delta
        self.param_str = param_str

        self._states: dict[str, TemplateVersionState] = {}
        # R10 fix: track distinct (fingerprint_base, window_id) pairs rather than raw transition count
        self._window_events: dict[str, set[str]] = {}
        self.raw_widening_transitions = 0

    def _wildcard_ratio(self, tokens: Sequence[str]) -> float:
        if not tokens:
            return 0.0
        wc = sum(1 for t in tokens if t == self.param_str)
        return wc / len(tokens)

    def register_template(
        self,
        template_key: str,
        tokens: Sequence[str],
        *,
        version: int = 1,
    ) -> TemplateVersionState:
        if not template_key:
            raise ValueError("template_key must be non-empty")
        if version < 1:
            raise ValueError("version must be >= 1")
        tok_tuple = validate_non_empty_tokens(list(tokens), context=f"template:{template_key}")
        state = TemplateVersionState(
            template_key=template_key,
            active_version=version,
            active_tokens=tok_tuple,
            latest_version=version,
            latest_tokens=tok_tuple,
        )
        self._states[template_key] = state
        return state

    def evaluate_risk_reasons(
        self,
        old_tokens: Sequence[str],
        new_tokens: Sequence[str],
        *,
        flow_trust_tier: str = "standard",
        flow_drop: bool = False,
        flow_sample_permille: int = 1000,
        flow_redact: bool = False,
        flow_archive_payload_mode: str = "redacted",
        flow_name: str | None = None,
        absorbed_flows: Iterable[str | None] | None = None,
    ) -> tuple[str, ...]:
        """Return the reasons a widening must be pinned for human re-decision (empty = benign).

        ``absorbed_flows`` has one entry per OTHER template/fingerprint whose events the
        widened template now also matches: the flow that other template was bound to, or
        ``None`` if it was unbound. The widened template's own flow is ``flow_name``. Pass an
        empty list when it absorbs nothing; omitting it (``None``) means unknown and forces a
        re-decision.
        """
        reasons: list[str] = []
        tier = (flow_trust_tier or "standard").strip().lower()
        if tier == "high":
            reasons.append("high_trust_flow")
        if flow_drop:
            reasons.append("lossy_drop_flow")
        if flow_sample_permille < 1000:
            reasons.append("lossy_sample_flow")
        raw_vault = (flow_archive_payload_mode or "").strip().lower() == "raw_vault"
        if flow_redact:
            reasons.append("redacting_flow")
        if raw_vault:
            reasons.append("raw_vault_flow")
        # A caller that does not say what the widened template absorbs gets a re-decision, never a
        # silent auto-carry: unknown is treated as risky (fail closed).
        if absorbed_flows is None:
            reasons.append("absorbed_flows_unknown")
        absorbed = list(absorbed_flows or ())
        if any(f is None or f != flow_name for f in absorbed):
            reasons.append("absorbs_other_flow_events")
        destructive = (
            flow_drop or flow_sample_permille < 1000 or flow_redact or raw_vault
        )
        if absorbed and destructive:
            reasons.append("destructive_flow_absorbs_events")
        if old_tokens and new_tokens and old_tokens[0] != self.param_str and new_tokens[0] == self.param_str:
            reasons.append("head_token_widened_to_wildcard")

        old_ratio = self._wildcard_ratio(old_tokens)
        new_ratio = self._wildcard_ratio(new_tokens)
        if new_ratio > self.max_wildcard_ratio:
            reasons.append("wildcard_ratio_exceeded")
        if (new_ratio - old_ratio) > self.max_wildcard_delta + 1e-12:
            reasons.append("wildcard_delta_exceeded")
        return tuple(reasons)

    def record_widening(
        self,
        *,
        fingerprint_base: str,
        template_key: str,
        old_tokens: Sequence[str],
        new_tokens: Sequence[str],
        window_id: str,
        flow_trust_tier: str = "standard",
        flow_drop: bool = False,
        flow_sample_permille: int = 1000,
        flow_redact: bool = False,
        flow_archive_payload_mode: str = "redacted",
        flow_name: str | None = None,
        absorbed_flows: Iterable[str | None] | None = None,
    ) -> WideningDecision:
        if not window_id:
            raise ValueError("window_id must be non-empty")
        old_tuple = validate_non_empty_tokens(list(old_tokens), context=f"old:{template_key}")
        new_tuple = validate_non_empty_tokens(list(new_tokens), context=f"new:{template_key}")

        self.raw_widening_transitions += 1
        # Spike 001 R10 fix: deduplicate by (fingerprint_base, window_id)
        self._window_events.setdefault(window_id, set()).add(fingerprint_base)

        state = self._states.get(template_key)
        if state is None:
            state = self.register_template(template_key, old_tuple, version=1)

        old_version = state.latest_version
        new_version = old_version + 1
        reasons = self.evaluate_risk_reasons(
            state.active_tokens,
            new_tuple,
            flow_trust_tier=flow_trust_tier,
            flow_drop=flow_drop,
            flow_sample_permille=flow_sample_permille,
            flow_redact=flow_redact,
            flow_archive_payload_mode=flow_archive_payload_mode,
            flow_name=flow_name,
            absorbed_flows=absorbed_flows,
        )

        # If already awaiting approval or if risk reasons trigger, keep active_version pinned
        if state.awaiting_approval or reasons:
            combined_reasons = tuple(dict.fromkeys((*state.pending_reasons, *reasons)))
            updated = TemplateVersionState(
                template_key=template_key,
                active_version=state.active_version,
                active_tokens=state.active_tokens,
                latest_version=new_version,
                latest_tokens=new_tuple,
                pending_version=new_version,
                pending_tokens=new_tuple,
                pending_reasons=combined_reasons,
            )
            self._states[template_key] = updated
            return WideningDecision(
                fingerprint_base=fingerprint_base,
                template_key=template_key,
                window_id=window_id,
                old_version=old_version,
                new_version=new_version,
                active_version=updated.active_version,
                pending_version=updated.pending_version,
                auto_carried=False,
                reasons=combined_reasons,
            )

        # Benign tail-slot generalization on non-lossy flow: auto-carry
        updated = TemplateVersionState(
            template_key=template_key,
            active_version=new_version,
            active_tokens=new_tuple,
            latest_version=new_version,
            latest_tokens=new_tuple,
        )
        self._states[template_key] = updated
        return WideningDecision(
            fingerprint_base=fingerprint_base,
            template_key=template_key,
            window_id=window_id,
            old_version=old_version,
            new_version=new_version,
            active_version=updated.active_version,
            pending_version=None,
            auto_carried=True,
            reasons=(),
        )

    def approve_widening(self, template_key: str) -> int:
        state = self._states.get(template_key)
        if state is None:
            raise KeyError(f"Unknown template_key: {template_key!r}")
        if state.pending_version is None or state.pending_tokens is None:
            return state.active_version
        promoted = TemplateVersionState(
            template_key=template_key,
            active_version=state.pending_version,
            active_tokens=state.pending_tokens,
            latest_version=state.latest_version,
            latest_tokens=state.latest_tokens,
        )
        self._states[template_key] = promoted
        return promoted.active_version

    def reject_widening(self, template_key: str) -> int:
        state = self._states.get(template_key)
        if state is None:
            raise KeyError(f"Unknown template_key: {template_key!r}")
        if state.pending_version is None:
            return state.active_version
        kept = TemplateVersionState(
            template_key=template_key,
            active_version=state.active_version,
            active_tokens=state.active_tokens,
            latest_version=state.latest_version,
            latest_tokens=state.latest_tokens,
        )
        self._states[template_key] = kept
        return kept.active_version

    def get_state(self, template_key: str) -> TemplateVersionState | None:
        return self._states.get(template_key)

    def get_active_template(self, template_key: str) -> tuple[str, int, tuple[str, ...]]:
        state = self._states.get(template_key)
        if state is None:
            raise KeyError(f"Unknown template_key: {template_key!r}")
        return state.template_key, state.active_version, state.active_tokens

    def is_awaiting_approval(self, template_key: str) -> bool:
        state = self._states.get(template_key)
        return bool(state is not None and state.awaiting_approval)

    def count_window_decision_events(self, window_id: str) -> int:
        return len(self._window_events.get(window_id, ()))

    def total_distinct_window_events(self) -> int:
        return sum(len(fps) for fps in self._window_events.values())

    def all_states(self) -> dict[str, TemplateVersionState]:
        return dict(self._states)
