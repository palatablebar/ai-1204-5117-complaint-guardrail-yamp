"""Welford stable variance reducer and zero-exposure-safe complaint rate engine."""

from __future__ import annotations

import math
from typing import Sequence

from .contracts import (
    ArmGuardrailAssessment,
    ComplaintStreamFrame,
    GuardrailStatus,
    GuardrailThresholds,
    WelfordStats,
)


class WelfordAccumulator:
    """Numerically stable single-pass mean/variance reducer with Chan parallel merge."""

    def __init__(self) -> None:
        self.count: int = 0
        self.mean: float = 0.0
        self.m2: float = 0.0

    def update(self, value: float) -> None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"Welford sample must be numeric, got {type(value).__name__}")
        x = float(value)
        if not math.isfinite(x):
            raise ValueError(f"Welford sample must be finite, got {value}")
        self.count += 1
        delta = x - self.mean
        self.mean += delta / self.count
        delta2 = x - self.mean
        self.m2 += delta * delta2

    def update_many(self, values: Sequence[float]) -> None:
        for val in values:
            self.update(val)

    def merge(self, other: "WelfordAccumulator") -> "WelfordAccumulator":
        """Combine two Welford accumulators using Chan's parallel variance formula."""
        merged = WelfordAccumulator()
        if self.count == 0:
            merged.count = other.count
            merged.mean = other.mean
            merged.m2 = other.m2
            return merged
        if other.count == 0:
            merged.count = self.count
            merged.mean = self.mean
            merged.m2 = self.m2
            return merged
        total = self.count + other.count
        delta = other.mean - self.mean
        merged.count = total
        merged.mean = self.mean + delta * (other.count / total)
        merged.m2 = self.m2 + other.m2 + (delta * delta) * (self.count * other.count / total)
        return merged

    def finalize(self) -> WelfordStats:
        if self.count == 0:
            return WelfordStats(
                count=0,
                mean=0.0,
                m2=0.0,
                sample_variance=0.0,
                population_variance=0.0,
                std_error=0.0,
            )
        m2_clamped = max(0.0, self.m2)
        pop_var = m2_clamped / self.count
        sample_var = m2_clamped / (self.count - 1) if self.count > 1 else 0.0
        std_err = math.sqrt(sample_var / self.count) if self.count > 1 else 0.0
        return WelfordStats(
            count=self.count,
            mean=self.mean,
            m2=m2_clamped,
            sample_variance=sample_var,
            population_variance=pop_var,
            std_error=std_err,
        )


def safe_ratio_and_wilson_upper(
    numerator: int,
    denominator: int,
    z: float = 1.96,
) -> tuple[float | None, float | None, str | None]:
    """Compute rate and Wilson upper bound with explicit zero/invalid denominator semantics."""
    if denominator <= 0:
        return None, None, "zero_or_nonpositive_exposure"
    if numerator < 0:
        return None, None, "negative_complaint_count"
    if numerator > denominator:
        return None, None, "complaint_count_exceeds_exposure"
    n = float(denominator)
    p = float(numerator) / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = p + z2 / (2.0 * n)
    margin = z * math.sqrt((p * (1.0 - p) / n) + (z2 / (4.0 * n * n)))
    upper = min(1.0, (center + margin) / denom)
    return p, upper, None


def validate_stream_frame(frame: ComplaintStreamFrame) -> tuple[bool, str | None]:
    """Check whether a single telemetry frame is clean or must be quarantined."""
    if not frame.campaign_id or not frame.campaign_id.strip():
        return False, "empty_campaign_id"
    if not math.isfinite(frame.annoyance_score):
        return False, "nonfinite_annoyance_score"
    if frame.delivered_count < 0:
        return False, "negative_delivered_count"
    if frame.dismiss_count < 0 or frame.unsubscribe_count < 0 or frame.report_count < 0:
        return False, "negative_complaint_counter"
    if frame.delivered_count == 0:
        if frame.dismiss_count > 0 or frame.unsubscribe_count > 0 or frame.report_count > 0:
            return False, "complaints_without_delivery_exposure"
        return True, None
    if (
        frame.dismiss_count > frame.delivered_count
        or frame.unsubscribe_count > frame.delivered_count
        or frame.report_count > frame.delivered_count
    ):
        return False, "complaint_exceeds_delivered_exposure"
    return True, None


def evaluate_arm_guardrail(
    campaign_id: str,
    frames: Sequence[ComplaintStreamFrame],
    thresholds: GuardrailThresholds,
    baseline_composite_rate: float | None = None,
) -> ArmGuardrailAssessment:
    """Evaluate all frames of one push campaign arm with zero-exposure protection and Welford stats."""
    total_delivered = 0
    total_dismiss = 0
    total_unsub = 0
    total_report = 0
    quarantined = 0
    anomaly_reasons: list[str] = []
    welford = WelfordAccumulator()

    for frame in frames:
        ok, err_tag = validate_stream_frame(frame)
        if not ok:
            quarantined += 1
            if err_tag and err_tag not in anomaly_reasons:
                anomaly_reasons.append(err_tag)
            continue
        total_delivered += frame.delivered_count
        total_dismiss += frame.dismiss_count
        total_unsub += frame.unsubscribe_count
        total_report += frame.report_count
        if frame.delivered_count > 0:
            frame_composite = (
                thresholds.dismiss_weight * frame.dismiss_count
                + thresholds.unsubscribe_weight * frame.unsubscribe_count
                + thresholds.report_weight * frame.report_count
            ) / float(frame.delivered_count)
            sample_val = frame.annoyance_score if frame.annoyance_score > 0.0 else frame_composite
            welford.update(sample_val)

    stats = welford.finalize()

    if total_delivered == 0:
        if quarantined > 0:
            return ArmGuardrailAssessment(
                campaign_id=campaign_id,
                status=GuardrailStatus.ANOMALOUS_DENOMINATOR,
                delivered_count=0,
                dismiss_count=0,
                unsubscribe_count=0,
                report_count=0,
                dismiss_rate=None,
                unsubscribe_rate=None,
                report_rate=None,
                composite_rate=None,
                wilson_upper_report=None,
                z_score_vs_baseline=None,
                annoyance_stats=stats,
                breach_reasons=tuple(anomaly_reasons),
                quarantined_frames=quarantined,
            )
        return ArmGuardrailAssessment(
            campaign_id=campaign_id,
            status=GuardrailStatus.INSUFFICIENT_EXPOSURE,
            delivered_count=0,
            dismiss_count=0,
            unsubscribe_count=0,
            report_count=0,
            dismiss_rate=None,
            unsubscribe_rate=None,
            report_rate=None,
            composite_rate=None,
            wilson_upper_report=None,
            z_score_vs_baseline=None,
            annoyance_stats=stats,
            breach_reasons=("zero_exposure_denominator",),
            quarantined_frames=quarantined,
        )

    dismiss_rate, _, d_err = safe_ratio_and_wilson_upper(total_dismiss, total_delivered, thresholds.wilson_z)
    unsub_rate, _, u_err = safe_ratio_and_wilson_upper(total_unsub, total_delivered, thresholds.wilson_z)
    report_rate, wilson_upper_report, r_err = safe_ratio_and_wilson_upper(
        total_report, total_delivered, thresholds.wilson_z
    )
    if d_err or u_err or r_err or dismiss_rate is None or unsub_rate is None or report_rate is None:
        return ArmGuardrailAssessment(
            campaign_id=campaign_id,
            status=GuardrailStatus.ANOMALOUS_DENOMINATOR,
            delivered_count=total_delivered,
            dismiss_count=total_dismiss,
            unsubscribe_count=total_unsub,
            report_count=total_report,
            dismiss_rate=dismiss_rate,
            unsubscribe_rate=unsub_rate,
            report_rate=report_rate,
            composite_rate=None,
            wilson_upper_report=wilson_upper_report,
            z_score_vs_baseline=None,
            annoyance_stats=stats,
            breach_reasons=tuple(r for r in (d_err, u_err, r_err) if r),
            quarantined_frames=quarantined,
        )

    composite_rate = (
        thresholds.dismiss_weight * dismiss_rate
        + thresholds.unsubscribe_weight * unsub_rate
        + thresholds.report_weight * report_rate
    )

    z_score: float | None = None
    if baseline_composite_rate is not None and stats.std_error > 1e-12:
        z_score = (composite_rate - baseline_composite_rate) / stats.std_error

    if total_delivered < thresholds.min_exposure:
        return ArmGuardrailAssessment(
            campaign_id=campaign_id,
            status=GuardrailStatus.INSUFFICIENT_EXPOSURE,
            delivered_count=total_delivered,
            dismiss_count=total_dismiss,
            unsubscribe_count=total_unsub,
            report_count=total_report,
            dismiss_rate=dismiss_rate,
            unsubscribe_rate=unsub_rate,
            report_rate=report_rate,
            composite_rate=composite_rate,
            wilson_upper_report=wilson_upper_report,
            z_score_vs_baseline=z_score,
            annoyance_stats=stats,
            breach_reasons=(f"below_min_exposure:{total_delivered}<{thresholds.min_exposure}",),
            quarantined_frames=quarantined,
        )

    breach_reasons: list[str] = []
    is_critical = False
    if report_rate >= thresholds.critical_report_rate:
        is_critical = True
        breach_reasons.append(f"critical_report_rate:{report_rate:.4f}>={thresholds.critical_report_rate:.4f}")
    elif report_rate > thresholds.max_report_rate:
        breach_reasons.append(f"report_rate_breach:{report_rate:.4f}>{thresholds.max_report_rate:.4f}")

    if unsub_rate >= thresholds.critical_unsubscribe_rate:
        is_critical = True
        breach_reasons.append(
            f"critical_unsubscribe_rate:{unsub_rate:.4f}>={thresholds.critical_unsubscribe_rate:.4f}"
        )
    elif unsub_rate > thresholds.max_unsubscribe_rate:
        breach_reasons.append(f"unsubscribe_rate_breach:{unsub_rate:.4f}>{thresholds.max_unsubscribe_rate:.4f}")

    if dismiss_rate > thresholds.max_dismiss_rate:
        breach_reasons.append(f"dismiss_rate_breach:{dismiss_rate:.4f}>{thresholds.max_dismiss_rate:.4f}")
    if composite_rate > thresholds.max_composite_complaint_rate:
        breach_reasons.append(
            f"composite_rate_breach:{composite_rate:.4f}>{thresholds.max_composite_complaint_rate:.4f}"
        )
    if z_score is not None and z_score > thresholds.max_z_score_breach:
        breach_reasons.append(f"z_score_spike:{z_score:.2f}>{thresholds.max_z_score_breach:.2f}")

    if is_critical:
        status = GuardrailStatus.CRITICAL_BREACH
    elif breach_reasons:
        status = GuardrailStatus.BREACHED
    elif (
        wilson_upper_report is not None
        and wilson_upper_report > thresholds.max_report_rate
        and report_rate > thresholds.max_report_rate * 0.75
    ):
        status = GuardrailStatus.WARNING
        breach_reasons.append(f"wilson_upper_report_near_limit:{wilson_upper_report:.4f}")
    else:
        status = GuardrailStatus.HEALTHY

    return ArmGuardrailAssessment(
        campaign_id=campaign_id,
        status=status,
        delivered_count=total_delivered,
        dismiss_count=total_dismiss,
        unsubscribe_count=total_unsub,
        report_count=total_report,
        dismiss_rate=dismiss_rate,
        unsubscribe_rate=unsub_rate,
        report_rate=report_rate,
        composite_rate=composite_rate,
        wilson_upper_report=wilson_upper_report,
        z_score_vs_baseline=z_score,
        annoyance_stats=stats,
        breach_reasons=tuple(breach_reasons),
        quarantined_frames=quarantined,
    )
