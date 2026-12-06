"""Public contracts for M5 strict pre-experiment CUPED lift estimation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class CovariateLeakageError(ValueError):
    """Raised when covariate timestamps cross experiment_start_ts in strict rejection mode."""

    def __init__(self, leaked_count: int, experiment_start_ts: int, sample_reader_ids: tuple[str, ...]) -> None:
        self.leaked_count = leaked_count
        self.experiment_start_ts = experiment_start_ts
        self.sample_reader_ids = sample_reader_ids
        super().__init__(
            f"Detected {leaked_count} future-period covariate leakage row(s) crossing "
            f"experiment_start_ts={experiment_start_ts}: {', '.join(sample_reader_ids[:5])}"
        )


@dataclass(frozen=True)
class ReaderMetricObservation:
    """Single reader observation pairing historical pre-period covariate X and post-period outcome Y."""

    reader_id: str
    arm_id: str
    is_treatment: bool
    pre_covariate_x: float
    outcome_y: float
    covariate_window_end_ts: int
    outcome_window_start_ts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "reader_id": self.reader_id,
            "arm_id": self.arm_id,
            "is_treatment": self.is_treatment,
            "pre_covariate_x": self.pre_covariate_x,
            "outcome_y": self.outcome_y,
            "covariate_window_end_ts": self.covariate_window_end_ts,
            "outcome_window_start_ts": self.outcome_window_start_ts,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ReaderMetricObservation":
        return cls(
            reader_id=str(raw["reader_id"]),
            arm_id=str(raw["arm_id"]),
            is_treatment=bool(raw["is_treatment"]),
            pre_covariate_x=float(raw["pre_covariate_x"]),
            outcome_y=float(raw["outcome_y"]),
            covariate_window_end_ts=int(raw["covariate_window_end_ts"]),
            outcome_window_start_ts=int(raw["outcome_window_start_ts"]),
        )


@dataclass(frozen=True)
class CupedPolicyConfig:
    """Configuration controlling CUPED confidence level, variance floor, and leakage handling."""

    confidence_z: float = 1.96
    min_covariate_variance: float = 1e-12
    min_arm_samples: int = 10
    reject_on_leakage: bool = False

    @classmethod
    def from_policy(cls, policy: dict[str, Any]) -> "CupedPolicyConfig":
        defaults = policy.get("channel_defaults", {})
        cuped = policy.get("cuped_settings", {})
        return cls(
            confidence_z=float(cuped.get("confidence_z", 1.96)),
            min_covariate_variance=float(cuped.get("min_covariate_variance", 1e-12)),
            min_arm_samples=int(defaults.get("min_exposure_for_cuped", 30)),
            reject_on_leakage=bool(cuped.get("reject_on_leakage", False)),
        )


@dataclass(frozen=True)
class LeakageAuditSummary:
    """Diagnostic record of covariate rows blocked for crossing experiment start boundary."""

    total_input_rows: int
    clean_pre_period_rows: int
    leaked_rows_blocked: int
    invalid_rows_dropped: int
    leaked_reader_ids: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_input_rows": self.total_input_rows,
            "clean_pre_period_rows": self.clean_pre_period_rows,
            "leaked_rows_blocked": self.leaked_rows_blocked,
            "invalid_rows_dropped": self.invalid_rows_dropped,
            "leaked_reader_ids": list(self.leaked_reader_ids[:10]),
        }


@dataclass(frozen=True)
class CupedEstimateResult:
    """Variance-reduced CUPED treatment effect estimate with anti-leakage provenance."""

    channel_id: str
    edition: int
    config_hash: str
    experiment_start_ts: int
    status: str
    control_n: int
    treatment_n: int
    raw_control_mean: float | None
    raw_treatment_mean: float | None
    raw_lift: float | None
    raw_se: float | None
    cuped_theta: float
    cuped_control_mean: float | None
    cuped_treatment_mean: float | None
    cuped_lift: float | None
    cuped_se: float | None
    variance_reduction_ratio: float
    z_score: float | None
    ci_lower: float | None
    ci_upper: float | None
    statistically_significant: bool
    leakage_audit: LeakageAuditSummary

    def to_dict(self) -> dict[str, Any]:
        def _rnd(val: float | None) -> float | None:
            return None if val is None else round(val, 6)

        return {
            "channel_id": self.channel_id,
            "edition": self.edition,
            "config_hash": self.config_hash,
            "experiment_start_ts": self.experiment_start_ts,
            "status": self.status,
            "control_n": self.control_n,
            "treatment_n": self.treatment_n,
            "raw_control_mean": _rnd(self.raw_control_mean),
            "raw_treatment_mean": _rnd(self.raw_treatment_mean),
            "raw_lift": _rnd(self.raw_lift),
            "raw_se": _rnd(self.raw_se),
            "cuped_theta": round(self.cuped_theta, 6),
            "cuped_control_mean": _rnd(self.cuped_control_mean),
            "cuped_treatment_mean": _rnd(self.cuped_treatment_mean),
            "cuped_lift": _rnd(self.cuped_lift),
            "cuped_se": _rnd(self.cuped_se),
            "variance_reduction_ratio": round(self.variance_reduction_ratio, 6),
            "z_score": _rnd(self.z_score),
            "ci_lower": _rnd(self.ci_lower),
            "ci_upper": _rnd(self.ci_upper),
            "statistically_significant": self.statistically_significant,
            "leakage_audit": self.leakage_audit.to_dict(),
        }
