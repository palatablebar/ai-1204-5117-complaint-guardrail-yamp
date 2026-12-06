"""Circuit-breaker decision logic and deterministic stop-loss ticket generator."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from news_ab_sentinel.campaign_version_ctl.contracts import ChannelEditionRecord
from news_ab_sentinel.complaint_rate_guard.contracts import ChannelGuardrailReport, GuardrailStatus

from .contracts import KillSwitchDecision, KillSwitchPolicy, KillSwitchTicket


def evaluate_circuit_breaker(
    guardrail_report: ChannelGuardrailReport,
    active_edition: ChannelEditionRecord | None,
    policy: KillSwitchPolicy,
    last_tripped_ts: int | None = None,
    now_ts: int | None = None,
    force: bool = False,
) -> KillSwitchDecision:
    """Decide whether to trip the mutex channel kill switch based on edition freshness and severity."""
    channel_id = guardrail_report.channel_id
    if active_edition is None:
        return KillSwitchDecision(
            channel_id=channel_id,
            should_trip=False,
            decision_code="NO_ACTIVE_EDITION",
            severity="NONE",
            reason="Channel has no committed edition in WAL",
        )

    if (
        guardrail_report.edition != active_edition.edition
        or guardrail_report.config_hash != active_edition.config_hash
    ):
        return KillSwitchDecision(
            channel_id=channel_id,
            should_trip=False,
            decision_code="STALE_REPORT_IGNORED",
            severity="NONE",
            reason=(
                f"Guardrail report targets edition={guardrail_report.edition} "
                f"hash={guardrail_report.config_hash[:12]}, but WAL is at "
                f"edition={active_edition.edition} hash={active_edition.config_hash[:12]}"
            ),
        )

    if active_edition.status == "ROLLED_BACK" and not force:
        return KillSwitchDecision(
            channel_id=channel_id,
            should_trip=False,
            decision_code="ALREADY_ROLLED_BACK",
            severity="NONE",
            reason=f"Channel edition {active_edition.edition} is already on fallback strategy",
        )

    # Delivery reach is skewed: complaint rates are distorted by the traffic split itself,
    # so automatic tripping is held (annotations are carried on the guardrail report).
    if not force and (guardrail_report.traffic_skew_suspected or guardrail_report.kill_switch_suspended):
        return KillSwitchDecision(
            channel_id=channel_id,
            should_trip=False,
            decision_code="TRAFFIC_SKEW_SUSPENDED",
            severity="DATA_ALERT",
            reason=(
                "Delivered reach skew (SRM) distorts complaint metrics; kill switch suspended "
                "pending delivery rebalancing"
            ),
            tripped_campaigns=guardrail_report.tripped_campaigns,
        )

    if force:
        return KillSwitchDecision(
            channel_id=channel_id,
            should_trip=True,
            decision_code="MANUAL_FORCE_TRIP",
            severity="CRITICAL",
            reason="Operator forced kill-switch rollback to safe fallback strategy",
            tripped_campaigns=guardrail_report.tripped_campaigns,
        )

    if not guardrail_report.should_trip_kill_switch:
        return KillSwitchDecision(
            channel_id=channel_id,
            should_trip=False,
            decision_code=f"NO_BREACH_{guardrail_report.overall_status.value}",
            severity=guardrail_report.severity,
            reason=f"Guardrail status is {guardrail_report.overall_status.value}; kill switch remains armed",
        )

    is_critical = guardrail_report.overall_status == GuardrailStatus.CRITICAL_BREACH
    if (
        last_tripped_ts is not None
        and now_ts is not None
        and (now_ts - last_tripped_ts) < policy.cooldown_seconds
    ):
        if not (is_critical and policy.allow_critical_cooldown_override):
            return KillSwitchDecision(
                channel_id=channel_id,
                should_trip=False,
                decision_code="COOLDOWN_SUPPRESSED",
                severity=guardrail_report.severity,
                reason=(
                    f"Within cooldown window ({now_ts - last_tripped_ts}s < {policy.cooldown_seconds}s)"
                ),
                tripped_campaigns=guardrail_report.tripped_campaigns,
            )

    if is_critical and not policy.auto_rollback_on_critical:
        return KillSwitchDecision(
            channel_id=channel_id,
            should_trip=False,
            decision_code="AUTO_ROLLBACK_DISABLED",
            severity=guardrail_report.severity,
            reason="Policy disables automatic rollback on critical breaches",
            tripped_campaigns=guardrail_report.tripped_campaigns,
        )

    reason_text = (
        f"Guardrail {guardrail_report.overall_status.value} triggered by campaign(s): "
        f"{', '.join(guardrail_report.tripped_campaigns) or 'unknown'}"
    )
    return KillSwitchDecision(
        channel_id=channel_id,
        should_trip=True,
        decision_code="TRIP_CRITICAL_ROLLBACK" if is_critical else "TRIP_BREACH_ROLLBACK",
        severity=guardrail_report.severity,
        reason=reason_text,
        tripped_campaigns=guardrail_report.tripped_campaigns,
    )


def build_ticket_identifier(
    channel_id: str,
    source_edition: int,
    rollback_edition: int,
    source_config_hash: str,
) -> str:
    """Create a deterministic, collision-resistant ticket identifier."""
    raw = f"{channel_id}:{source_edition}->{rollback_edition}:{source_config_hash}".encode("utf-8")
    return "kst-" + hashlib.sha256(raw).hexdigest()[:14]


def assemble_kill_switch_ticket(
    guardrail_report: ChannelGuardrailReport,
    decision: KillSwitchDecision,
    source_edition_record: ChannelEditionRecord,
    rollback_edition_record: ChannelEditionRecord,
    fallback_strategy: str,
) -> KillSwitchTicket:
    """Assemble an immutable stop-loss ticket capturing complete breach and rollback provenance."""
    breach_details: list[str] = []
    for arm in guardrail_report.arms:
        if arm.breach_reasons:
            for item in arm.breach_reasons:
                breach_details.append(f"{arm.campaign_id}:{item}")

    ticket_id = build_ticket_identifier(
        channel_id=source_edition_record.channel_id,
        source_edition=source_edition_record.edition,
        rollback_edition=rollback_edition_record.edition,
        source_config_hash=source_edition_record.config_hash,
    )
    created_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    return KillSwitchTicket(
        ticket_id=ticket_id,
        channel_id=source_edition_record.channel_id,
        source_edition=source_edition_record.edition,
        rollback_edition=rollback_edition_record.edition,
        source_config_hash=source_edition_record.config_hash,
        rollback_config_hash=rollback_edition_record.config_hash,
        fallback_strategy=fallback_strategy,
        severity=decision.severity,
        trigger_reason=decision.reason,
        tripped_campaigns=decision.tripped_campaigns,
        breach_details=tuple(breach_details),
        created_at=created_at,
    )
