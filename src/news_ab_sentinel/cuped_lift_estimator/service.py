"""Service facade for M5 strict pre-experiment CUPED lift estimation."""

from __future__ import annotations

from typing import Any, Sequence

from news_ab_sentinel.campaign_version_ctl.contracts import ChannelEditionRecord
from news_ab_sentinel.complaint_rate_guard.contracts import ChannelGuardrailReport, GuardrailStatus

from .contracts import (
    CupedEstimateResult,
    CupedPolicyConfig,
    ReaderMetricObservation,
)
from .covariate_math import compute_cuped_estimate


class CupedLiftEstimatorService:
    """Computes variance-reduced push engagement lifts using strictly pre-experiment covariates."""

    def __init__(self, config: CupedPolicyConfig | None = None) -> None:
        self.config = config or CupedPolicyConfig()

    def estimate_lift(
        self,
        channel_id: str,
        edition: int,
        config_hash: str,
        experiment_start_ts: int,
        observations: Sequence[ReaderMetricObservation],
        config: CupedPolicyConfig | None = None,
    ) -> CupedEstimateResult:
        """Compute CUPED lift while strictly blocking covariates crossing experiment_start_ts."""
        active_cfg = config or self.config
        return compute_cuped_estimate(
            channel_id=channel_id,
            edition=edition,
            config_hash=config_hash,
            experiment_start_ts=experiment_start_ts,
            observations=observations,
            config=active_cfg,
            enforce_pre_period_guard=True,
        )

    def estimate_for_edition(
        self,
        edition_record: ChannelEditionRecord,
        experiment_start_ts: int,
        observations: Sequence[ReaderMetricObservation],
        guardrail_report: ChannelGuardrailReport | None = None,
        config: CupedPolicyConfig | None = None,
    ) -> dict[str, Any]:
        """Run CUPED lift estimation bound to an M3 edition and annotate M4 guardrail safety."""
        estimate = self.estimate_lift(
            channel_id=edition_record.channel_id,
            edition=edition_record.edition,
            config_hash=edition_record.config_hash,
            experiment_start_ts=experiment_start_ts,
            observations=observations,
            config=config,
        )
        ship_eligible = (
            estimate.statistically_significant
            and (estimate.cuped_lift or 0.0) > 0.0
            and (
                guardrail_report is None
                or guardrail_report.overall_status == GuardrailStatus.HEALTHY
            )
        )
        return {
            "estimate": estimate.to_dict(),
            "guardrail_status": (
                guardrail_report.overall_status.value if guardrail_report is not None else "UNCHECKED"
            ),
            "ship_eligible": ship_eligible,
        }

    def diagnose_leakage_bias(
        self,
        channel_id: str,
        edition: int,
        config_hash: str,
        experiment_start_ts: int,
        observations: Sequence[ReaderMetricObservation],
        config: CupedPolicyConfig | None = None,
    ) -> dict[str, Any]:
        """Contrast strict pre-period CUPED against an unguarded calculation to quantify bias."""
        active_cfg = config or self.config
        strict_cfg = CupedPolicyConfig(
            confidence_z=active_cfg.confidence_z,
            min_covariate_variance=active_cfg.min_covariate_variance,
            min_arm_samples=active_cfg.min_arm_samples,
            reject_on_leakage=False,
        )
        strict_res = compute_cuped_estimate(
            channel_id=channel_id,
            edition=edition,
            config_hash=config_hash,
            experiment_start_ts=experiment_start_ts,
            observations=observations,
            config=strict_cfg,
            enforce_pre_period_guard=True,
        )
        unguarded_res = compute_cuped_estimate(
            channel_id=channel_id,
            edition=edition,
            config_hash=config_hash,
            experiment_start_ts=experiment_start_ts,
            observations=observations,
            config=strict_cfg,
            enforce_pre_period_guard=False,
        )
        bias_delta = None
        if strict_res.cuped_lift is not None and unguarded_res.cuped_lift is not None:
            bias_delta = round(unguarded_res.cuped_lift - strict_res.cuped_lift, 6)
        return {
            "strict_estimate": strict_res.to_dict(),
            "unguarded_leaky_estimate": unguarded_res.to_dict(),
            "leakage_bias_delta": bias_delta,
        }
