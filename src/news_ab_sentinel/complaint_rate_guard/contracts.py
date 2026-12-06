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


@dataclass(frozen=True)
class ComplaintStreamFrame:
    """Single time-bucket telemetry frame for a push campaign arm."""

    campaign_id: str
    window_ts: int
    delivered_count: int
    dismiss_count: int
    unsubscribe_count: int
    report_count: int
    annoyance_score: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "campaign_id": self.campaign_id,
            "window_ts": self.window_ts,
            "delivered_count": self.delivered_count,
            "dismiss_count": self.dismiss_count,
            "unsubscribe_count": self.unsubscribe_count,
            "report_count": self.report_count,
            "annoyance_score": self.annoyance_score,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ComplaintStreamFrame":
        return cls(
            campaign_id=str(raw["campaign_id"]),
            window_ts=int(raw["window_ts"]),
            delivered_count=int(raw["delivered_count"]),
            dismiss_count=int(raw["dismiss_count"]),
            unsubscribe_count=int(raw["unsubscribe_count"]),
            report_count=int(raw["report_count"]),
            annoyance_score=float(raw.get("annoyance_score", 0.0)),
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
            "annoyance_stats": self.annoyance_stats.to_dict(),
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
            "arms": [arm.to_dict() for arm in self.arms],
        }
