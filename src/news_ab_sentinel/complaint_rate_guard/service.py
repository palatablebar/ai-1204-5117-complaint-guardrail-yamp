"""Service facade for M4 real-time negative complaint rate guardrail monitoring."""

from __future__ import annotations

from collections import defaultdict
from typing import Sequence

from news_ab_sentinel.campaign_version_ctl.contracts import ChannelEditionRecord

from .contracts import (
    ArmGuardrailAssessment,
    ChannelGuardrailReport,
    ComplaintStreamFrame,
    GuardrailStatus,
    GuardrailThresholds,
    WelfordStats,
)
from .guardrail_calc import WelfordAccumulator, evaluate_arm_guardrail


class ComplaintRateGuardService:
    """Monitors push dismissal, unsubscribe, and abuse report streams against guardrail limits."""

    def __init__(self, thresholds: GuardrailThresholds | None = None) -> None:
        self.thresholds = thresholds or GuardrailThresholds()

    def reduce_telemetry_welford(self, samples: Sequence[float]) -> WelfordStats:
        """Compute numerically stable mean/variance over high-offset or micro-scale samples."""
        acc = WelfordAccumulator()
        acc.update_many(samples)
        return acc.finalize()

    def evaluate_channel_stream(
        self,
        channel_id: str,
        edition: int,
        config_hash: str,
        frames: Sequence[ComplaintStreamFrame],
        baseline_campaign_id: str | None = None,
        thresholds: GuardrailThresholds | None = None,
    ) -> ChannelGuardrailReport:
        """Evaluate negative complaint telemetry for all arms under a committed channel edition."""
        active_thresholds = thresholds or self.thresholds
        grouped: dict[str, list[ComplaintStreamFrame]] = defaultdict(list)
        for frame in frames:
            grouped[frame.campaign_id].append(frame)

        baseline_rate: float | None = None
        if baseline_campaign_id and baseline_campaign_id in grouped:
            base_assessment = evaluate_arm_guardrail(
                campaign_id=baseline_campaign_id,
                frames=grouped[baseline_campaign_id],
                thresholds=active_thresholds,
                baseline_composite_rate=None,
            )
            baseline_rate = base_assessment.composite_rate

        assessments: list[ArmGuardrailAssessment] = []
        tripped: list[str] = []
        total_quarantined = 0
        for cid in sorted(grouped.keys()):
            arm_baseline = None if cid == baseline_campaign_id else baseline_rate
            result = evaluate_arm_guardrail(
                campaign_id=cid,
                frames=grouped[cid],
                thresholds=active_thresholds,
                baseline_composite_rate=arm_baseline,
            )
            assessments.append(result)
            total_quarantined += result.quarantined_frames
            if result.status in {GuardrailStatus.BREACHED, GuardrailStatus.CRITICAL_BREACH}:
                tripped.append(cid)

        overall_status, severity, should_trip = self._summarize_channel_status(assessments)
        return ChannelGuardrailReport(
            channel_id=channel_id,
            edition=edition,
            config_hash=config_hash,
            overall_status=overall_status,
            should_trip_kill_switch=should_trip,
            severity=severity,
            arms=tuple(assessments),
            tripped_campaigns=tuple(tripped),
            total_quarantined_frames=total_quarantined,
        )

    def evaluate_for_edition(
        self,
        edition_record: ChannelEditionRecord,
        frames: Sequence[ComplaintStreamFrame],
        baseline_campaign_id: str | None = None,
        thresholds: GuardrailThresholds | None = None,
    ) -> ChannelGuardrailReport:
        """Evaluate guardrail telemetry bound directly to a committed M3 ChannelEditionRecord."""
        return self.evaluate_channel_stream(
            channel_id=edition_record.channel_id,
            edition=edition_record.edition,
            config_hash=edition_record.config_hash,
            frames=frames,
            baseline_campaign_id=baseline_campaign_id,
            thresholds=thresholds,
        )

    @staticmethod
    def _summarize_channel_status(
        assessments: Sequence[ArmGuardrailAssessment],
    ) -> tuple[GuardrailStatus, str, bool]:
        if not assessments:
            return GuardrailStatus.INSUFFICIENT_EXPOSURE, "NONE", False
        statuses = {arm.status for arm in assessments}
        if GuardrailStatus.CRITICAL_BREACH in statuses:
            return GuardrailStatus.CRITICAL_BREACH, "CRITICAL", True
        if GuardrailStatus.BREACHED in statuses:
            return GuardrailStatus.BREACHED, "HIGH", True
        if GuardrailStatus.ANOMALOUS_DENOMINATOR in statuses:
            return GuardrailStatus.ANOMALOUS_DENOMINATOR, "DATA_ALERT", False
        if GuardrailStatus.WARNING in statuses:
            return GuardrailStatus.WARNING, "LOW", False
        if all(arm.status == GuardrailStatus.INSUFFICIENT_EXPOSURE for arm in assessments):
            return GuardrailStatus.INSUFFICIENT_EXPOSURE, "NONE", False
        return GuardrailStatus.HEALTHY, "NONE", False
