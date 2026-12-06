"""Service facade for M4 real-time negative complaint rate guardrail monitoring."""

from __future__ import annotations

from collections import defaultdict
from typing import Mapping, Sequence

from news_ab_sentinel.campaign_version_ctl.contracts import ChannelEditionRecord

from .contracts import (
    ArmGuardrailAssessment,
    ChannelGuardrailReport,
    ComplaintStreamFrame,
    GuardrailStatus,
    GuardrailThresholds,
    WelfordStats,
)
from .guardrail_calc import (
    WelfordAccumulator,
    detect_traffic_skew,
    evaluate_arm_guardrail,
    validate_frame_provenance,
    validate_stream_frame,
)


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
        expected_delivery_shares: Mapping[str, float] | None = None,
        known_campaign_ids: set[str] | None = None,
        activity_start_ts: int | None = None,
        activity_end_ts: int | None = None,
        now_ts: int | None = None,
        max_frame_lateness_seconds: int | None = None,
    ) -> ChannelGuardrailReport:
        """Evaluate negative complaint telemetry for all arms under a committed channel edition.

        Telemetry that targets another version, belongs to an unknown campaign, arrives late,
        or falls outside the activity window is quarantined before it can influence any breach.
        The breach z-score is a same-caliber two-sample test over the frame-level composite
        complaint rate, pooling treatment and baseline variance. When delivered reach is
        skewed (SRM), the guardrail annotates the distortion and suspends automatic tripping.
        """
        active_thresholds = thresholds or self.thresholds
        lateness = (
            active_thresholds.max_frame_lateness_seconds
            if max_frame_lateness_seconds is None
            else max_frame_lateness_seconds
        )

        # Reject out-of-version / out-of-window / unknown-campaign frames up front so they
        # never contribute to delivered exposure, rates, or the significance test.
        kept: list[ComplaintStreamFrame] = []
        pre_quarantined = 0
        pre_reasons: list[str] = []
        for frame in frames:
            ok, err = validate_stream_frame(frame)
            if not ok:
                # Internal dirtiness is left to arm evaluation for its richer diagnostics.
                kept.append(frame)
                continue
            ok_prov, prov = validate_frame_provenance(
                frame=frame,
                expected_edition=edition,
                expected_config_hash=config_hash,
                known_campaign_ids=known_campaign_ids,
                activity_start_ts=activity_start_ts,
                activity_end_ts=activity_end_ts,
                now_ts=now_ts,
                max_frame_lateness_seconds=lateness,
            )
            if not ok_prov:
                pre_quarantined += 1
                if prov and prov not in pre_reasons:
                    pre_reasons.append(prov)
                continue
            kept.append(frame)

        grouped: dict[str, list[ComplaintStreamFrame]] = defaultdict(list)
        for frame in kept:
            grouped[frame.campaign_id].append(frame)

        # Baseline frame-level composite rate statistics for the same-caliber test.
        baseline_rate_stats: WelfordStats | None = None
        baseline_delivered = 0
        baseline_rate: float | None = None
        if baseline_campaign_id and baseline_campaign_id in grouped:
            base_assessment = evaluate_arm_guardrail(
                campaign_id=baseline_campaign_id,
                frames=grouped[baseline_campaign_id],
                thresholds=active_thresholds,
                baseline_composite_rate=None,
                expected_edition=edition,
                expected_config_hash=config_hash,
                known_campaign_ids=known_campaign_ids,
                activity_start_ts=activity_start_ts,
                activity_end_ts=activity_end_ts,
                now_ts=now_ts,
                max_frame_lateness_seconds=lateness,
            )
            baseline_rate = base_assessment.composite_rate
            baseline_delivered = base_assessment.delivered_count
            baseline_rate_stats = base_assessment.rate_stats

        assessments: list[ArmGuardrailAssessment] = []
        tripped: list[str] = []
        total_quarantined = pre_quarantined
        for cid in sorted(grouped.keys()):
            arm_baseline = None if cid == baseline_campaign_id else baseline_rate
            arm_baseline_stats = None if cid == baseline_campaign_id else baseline_rate_stats
            result = evaluate_arm_guardrail(
                campaign_id=cid,
                frames=grouped[cid],
                thresholds=active_thresholds,
                baseline_composite_rate=arm_baseline,
                baseline_rate_stats=arm_baseline_stats,
                baseline_delivered_count=baseline_delivered if cid != baseline_campaign_id else 0,
                expected_edition=edition,
                expected_config_hash=config_hash,
                known_campaign_ids=known_campaign_ids,
                activity_start_ts=activity_start_ts,
                activity_end_ts=activity_end_ts,
                now_ts=now_ts,
                max_frame_lateness_seconds=lateness,
            )
            assessments.append(result)
            total_quarantined += result.quarantined_frames
            if result.status in {GuardrailStatus.BREACHED, GuardrailStatus.CRITICAL_BREACH}:
                tripped.append(cid)

        # Traffic reach skew (SRM) check: if delivery is maldistributed, the complaint
        # rates themselves are distorted. Annotate and hold automatic tripping.
        delivered_by_arm = {arm.campaign_id: arm.delivered_count for arm in assessments}
        skew_suspected, skew_chi, skew_details = detect_traffic_skew(
            delivered_by_arm,
            expected_delivery_shares,
            z_critical=active_thresholds.traffic_skew_z_critical,
        )
        annotations: list[str] = []
        if skew_suspected:
            annotations.extend(skew_details)
            annotations.append(
                f"traffic_skew_suspended:chi_square={skew_chi:.2f}"
                if skew_chi is not None
                else "traffic_skew_suspended"
            )

        overall_status, severity, should_trip = self._summarize_channel_status(assessments)
        if skew_suspected:
            should_trip = False
            overall_status = GuardrailStatus.TRAFFIC_SKEW_SUSPENDED
            severity = "DATA_ALERT"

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
            traffic_skew_suspected=skew_suspected,
            traffic_skew_chi_square=skew_chi,
            traffic_skew_details=skew_details,
            kill_switch_suspended=skew_suspected,
            traffic_skew_annotations=tuple(annotations),
            quarantine_annotations=tuple(pre_reasons),
        )

    def evaluate_for_edition(
        self,
        edition_record: ChannelEditionRecord,
        frames: Sequence[ComplaintStreamFrame],
        baseline_campaign_id: str | None = None,
        thresholds: GuardrailThresholds | None = None,
        now_ts: int | None = None,
    ) -> ChannelGuardrailReport:
        """Evaluate guardrail telemetry bound directly to a committed M3 ChannelEditionRecord.

        The active edition supplies the admissible campaign set, expected delivery shares
        (slot band weights), and the activity window used to reject rogue telemetry.
        """
        known_ids, expected_shares, start_ts, end_ts = self._edition_context(edition_record)
        return self.evaluate_channel_stream(
            channel_id=edition_record.channel_id,
            edition=edition_record.edition,
            config_hash=edition_record.config_hash,
            frames=frames,
            baseline_campaign_id=baseline_campaign_id,
            thresholds=thresholds,
            expected_delivery_shares=expected_shares,
            known_campaign_ids=known_ids,
            activity_start_ts=start_ts,
            activity_end_ts=end_ts,
            now_ts=now_ts,
        )

    @staticmethod
    def _edition_context(
        edition_record: ChannelEditionRecord,
    ) -> tuple[set[str] | None, dict[str, float] | None, int | None, int | None]:
        payload = edition_record.snapshot_payload or {}
        bands = payload.get("bands") or []
        total_slots = int(payload.get("total_slots", 0))
        if not bands or total_slots <= 0:
            return None, None, None, None
        known_ids = {str(band["campaign_id"]) for band in bands}
        shares: dict[str, float] = {}
        for band in bands:
            slot_count = int(band["slot_end"]) - int(band["slot_start"])
            shares[str(band["campaign_id"])] = slot_count / float(total_slots)
        start_ts = min(int(band["start_ts"]) for band in bands)
        end_ts = max(int(band["end_ts"]) for band in bands)
        return known_ids, shares, start_ts, end_ts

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
