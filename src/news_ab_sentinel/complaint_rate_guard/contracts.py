"""Public contracts for M4 real-time negative complaint rate guardrail monitoring."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class GuardrailStatus(str, Enum):
    """Explicit guardrail health classification separating zero-exposure from healthy zero."""

    HEALTHY = "HEALTHY"
    WARNING = "WARNING"
    BREACHED = "BREACHED"
    CRITICAL_BREACH = "CRITICAL_BREACH"
    INSUFFICIENT_EXPOSURE = "INSUFFICIENT_EXPOSURE"
    ANOMALOUS_DENOMINATOR = "ANOMALOUS_DENOMINATOR"
    TRAFFIC_SKEW_SUSPENDED = "TRAFFIC_SKEW_SUSPENDED"


@dataclass(frozen=True)
class ComplaintStreamFrame:
    """Single time-bucket telemetry frame for a push campaign arm.

    Optional provenance fields (``edition``, ``config_hash``, ``observed_at_ts``) let the
    guardrail reject telemetry that targets a different campaign version, arrives late, or
    falls outside the active activity window before it can ever influence a breaker trip.
    """

    campaign_id: str
    window_ts: int
    delivered_count: int
    dismiss_count: int
    unsubscribe_count: int
    report_count: int
    annoyance_score: float = 0.0
    edition: int | None = None
    config_hash: str | None = None
    observed_at_ts: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "campaign_id": self.campaign_id,
            "window_ts": self.window_ts,
            "delivered_count": self.delivered_count,
            "dismiss_count": self.dismiss_count,
            "unsubscribe_count": self.unsubscribe_count,
            "report_count": self.report_count,
            "annoyance_score": self.annoyance_score,
            "edition": self.edition,
            "config_hash": self.config_hash,
            "observed_at_ts": self.observed_at_ts,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ComplaintStreamFrame":
        edition = raw.get("edition")
        config_hash = raw.get("config_hash")
        observed_at_ts = raw.get("observed_at_ts")
        return cls(
            campaign_id=str(raw["campaign_id"]),
            window_ts=int(raw["window_ts"]),
            delivered_count=int(raw["delivered_count"]),
            dismiss_count=int(raw["dismiss_count"]),
            unsubscribe_count=int(raw["unsubscribe_count"]),
            report_count=int(raw["report_count"]),
            annoyance_score=float(raw.get("annoyance_score", 0.0)),
            edition=None if edition is None else int(edition),
            config_hash=None if config_hash is None else str(config_hash),
            observed_at_ts=None if observed_at_ts is None else int(observed_at_ts),
        )


@dataclass(frozen=True)
class GuardrailThresholds:
    """Negative feedback thresholds and Wilson confidence bounds for push guardrails."""

    max_dismiss_rate: float = 0.18
    max_unsubscribe_rate: float = 0.015
    max_report_rate: float = 0.008
    max_composite_complaint_rate: float = 0.025
    critical_report_rate: float = 0.012
    critical_unsubscribe_rate: float = 0.022
    max_z_score_breach: float = 2.58
    wilson_z: float = 1.96
    min_exposure: int = 200
    dismiss_weight: float = 0.15
    unsubscribe_weight: float = 1.0
    report_weight: float = 2.5
    max_frame_lateness_seconds: int = 900
    traffic_skew_z_critical: float = 3.0902

    @classmethod
    def from_policy(cls, policy: dict[str, Any]) -> "GuardrailThresholds":
        defaults = policy.get("channel_defaults", {})
        guard = policy.get("guardrail_thresholds", {})
        ks = policy.get("kill_switch", {})
        weights = guard.get("composite_weights", {})
        return cls(
            max_dismiss_rate=float(guard.get("max_dismiss_rate", 0.18)),
            max_unsubscribe_rate=float(guard.get("max_unsubscribe_rate", 0.015)),
            max_report_rate=float(guard.get("max_report_rate", 0.008)),
            max_composite_complaint_rate=float(guard.get("max_composite_complaint_rate", 0.025)),
            critical_report_rate=float(ks.get("critical_report_rate", 0.012)),
            critical_unsubscribe_rate=float(ks.get("critical_unsubscribe_rate", 0.022)),
            max_z_score_breach=float(guard.get("max_z_score_breach", 2.58)),
            wilson_z=float(guard.get("wilson_z", 1.96)),
            min_exposure=int(defaults.get("min_exposure_for_guardrail", 200)),
            dismiss_weight=float(weights.get("dismiss", 0.15)),
            unsubscribe_weight=float(weights.get("unsubscribe", 1.0)),
            report_weight=float(weights.get("report", 2.5)),
            max_frame_lateness_seconds=int(guard.get("max_frame_lateness_seconds", 900)),
            traffic_skew_z_critical=float(guard.get("traffic_skew_z_critical", 3.0902)),
        )


@dataclass(frozen=True)
class WelfordStats:
    """Numerically stable summary produced by Welford's one-pass variance reduction."""

    count: int
    mean: float
    m2: float
    sample_variance: float
    population_variance: float
    std_error: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "mean": round(self.mean, 8),
            "m2": round(self.m2, 8),
            "sample_variance": round(self.sample_variance, 8),
            "population_variance": round(self.population_variance, 8),
            "std_error": round(self.std_error, 8),
        }


@dataclass(frozen=True)
class ArmGuardrailAssessment:
    """Per-campaign negative complaint guardrail assessment."""

    campaign_id: str
    status: GuardrailStatus
    delivered_count: int
    dismiss_count: int
    unsubscribe_count: int
    report_count: int
    dismiss_rate: float | None
    unsubscribe_rate: float | None
    report_rate: float | None
    composite_rate: float | None
    wilson_upper_report: float | None
    z_score_vs_baseline: float | None
    annoyance_stats: WelfordStats
    rate_stats: WelfordStats | None = None
    rate_standard_error: float | None = None
    baseline_composite_rate: float | None = None
    baseline_delivered_count: int = 0
    baseline_frame_count: int = 0
    breach_reasons: tuple[str, ...] = field(default_factory=tuple)
    quarantined_frames: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "campaign_id": self.campaign_id,
            "status": self.status.value,
            "delivered_count": self.delivered_count,
            "dismiss_count": self.dismiss_count,
            "unsubscribe_count": self.unsubscribe_count,
            "report_count": self.report_count,
            "dismiss_rate": None if self.dismiss_rate is None else round(self.dismiss_rate, 6),
            "unsubscribe_rate": None if self.unsubscribe_rate is None else round(self.unsubscribe_rate, 6),
            "report_rate": None if self.report_rate is None else round(self.report_rate, 6),
            "composite_rate": None if self.composite_rate is None else round(self.composite_rate, 6),
            "wilson_upper_report": (
                None if self.wilson_upper_report is None else round(self.wilson_upper_report, 6)
            ),
            "z_score_vs_baseline": (
                None if self.z_score_vs_baseline is None else round(self.z_score_vs_baseline, 6)
            ),
            "rate_standard_error": (
                None if self.rate_standard_error is None else round(self.rate_standard_error, 8)
            ),
            "baseline_composite_rate": (
                None if self.baseline_composite_rate is None else round(self.baseline_composite_rate, 6)
            ),
            "baseline_delivered_count": self.baseline_delivered_count,
            "baseline_frame_count": self.baseline_frame_count,
            "annoyance_stats": self.annoyance_stats.to_dict(),
            "rate_stats": None if self.rate_stats is None else self.rate_stats.to_dict(),
            "breach_reasons": list(self.breach_reasons),
            "quarantined_frames": self.quarantined_frames,
        }


@dataclass(frozen=True)
class ChannelGuardrailReport:
    """Channel-level negative complaint guardrail report bound to an edition and config digest."""

    channel_id: str
    edition: int
    config_hash: str
    overall_status: GuardrailStatus
    should_trip_kill_switch: bool
    severity: str
    arms: tuple[ArmGuardrailAssessment, ...]
    tripped_campaigns: tuple[str, ...]
    total_quarantined_frames: int
    traffic_skew_suspected: bool = False
    traffic_skew_chi_square: float | None = None
    traffic_skew_details: tuple[str, ...] = field(default_factory=tuple)
    kill_switch_suspended: bool = False
    traffic_skew_annotations: tuple[str, ...] = field(default_factory=tuple)
    quarantine_annotations: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel_id": self.channel_id,
            "edition": self.edition,
            "config_hash": self.config_hash,
            "overall_status": self.overall_status.value,
            "should_trip_kill_switch": self.should_trip_kill_switch,
            "severity": self.severity,
            "tripped_campaigns": list(self.tripped_campaigns),
            "total_quarantined_frames": self.total_quarantined_frames,
            "traffic_skew_suspected": self.traffic_skew_suspected,
            "traffic_skew_chi_square": (
                None if self.traffic_skew_chi_square is None else round(self.traffic_skew_chi_square, 6)
            ),
            "traffic_skew_details": list(self.traffic_skew_details),
            "kill_switch_suspended": self.kill_switch_suspended,
            "traffic_skew_annotations": list(self.traffic_skew_annotations),
            "quarantine_annotations": list(self.quarantine_annotations),
            "arms": [arm.to_dict() for arm in self.arms],
        }
