"""Pre-period anti-leakage filter and pooled bivariate Welford CUPED estimator."""

from __future__ import annotations

import math
from typing import Sequence

from .contracts import (
    CovariateLeakageError,
    CupedEstimateResult,
    CupedPolicyConfig,
    LeakageAuditSummary,
    ReaderMetricObservation,
)


def partition_strict_pre_period(
    observations: Sequence[ReaderMetricObservation],
    experiment_start_ts: int,
    reject_on_leakage: bool = False,
) -> tuple[list[ReaderMetricObservation], LeakageAuditSummary]:
    """Filter out rows whose covariate timestamp crosses experiment_start_ts (anti-leakage guard)."""
    clean: list[ReaderMetricObservation] = []
    leaked_ids: list[str] = []
    invalid_count = 0

    for row in observations:
        if not math.isfinite(row.pre_covariate_x) or not math.isfinite(row.outcome_y):
            invalid_count += 1
            continue
        # Strict causal ordering: covariate window MUST close on or before experiment start
        # and on or before the reader's outcome window starts.
        if (
            row.covariate_window_end_ts > experiment_start_ts
            or row.covariate_window_end_ts > row.outcome_window_start_ts
        ):
            leaked_ids.append(row.reader_id)
            continue
        clean.append(row)

    audit = LeakageAuditSummary(
        total_input_rows=len(observations),
        clean_pre_period_rows=len(clean),
        leaked_rows_blocked=len(leaked_ids),
        invalid_rows_dropped=invalid_count,
        leaked_reader_ids=tuple(leaked_ids),
    )
    if reject_on_leakage and leaked_ids:
        raise CovariateLeakageError(
            leaked_count=len(leaked_ids),
            experiment_start_ts=experiment_start_ts,
            sample_reader_ids=tuple(leaked_ids),
        )
    return clean, audit


def _welford_univariate(values: Sequence[float]) -> tuple[float, float]:
    """Return (mean, sample_variance) using Welford's one-pass recurrence."""
    n = 0
    mean = 0.0
    m2 = 0.0
    for val in values:
        n += 1
        delta = val - mean
        mean += delta / n
        m2 += delta * (val - mean)
    if n == 0:
        return 0.0, 0.0
    if n == 1:
        return mean, 0.0
    return mean, max(0.0, m2) / (n - 1)


def bivariate_welford_moments(xs: Sequence[float], ys: Sequence[float]) -> dict[str, float]:
    """Compute numerically stable mean_x, mean_y, var_x, var_y, and cov_xy in one pass."""
    if len(xs) != len(ys) or len(xs) == 0:
        return {"mean_x": 0.0, "mean_y": 0.0, "var_x": 0.0, "var_y": 0.0, "cov_xy": 0.0}
    n = 0
    mean_x = 0.0
    mean_y = 0.0
    m2_x = 0.0
    m2_y = 0.0
    c_xy = 0.0
    for x, y in zip(xs, ys):
        n += 1
        dx = x - mean_x
        mean_x += dx / n
        dy = y - mean_y
        mean_y += dy / n
        dx2 = x - mean_x
        dy2 = y - mean_y
        m2_x += dx * dx2
        m2_y += dy * dy2
        c_xy += dx * dy2
    if n < 2:
        return {"mean_x": mean_x, "mean_y": mean_y, "var_x": 0.0, "var_y": 0.0, "cov_xy": 0.0}
    denom = float(n - 1)
    return {
        "mean_x": mean_x,
        "mean_y": mean_y,
        "var_x": max(0.0, m2_x) / denom,
        "var_y": max(0.0, m2_y) / denom,
        "cov_xy": c_xy / denom,
    }


def compute_cuped_estimate(
    channel_id: str,
    edition: int,
    config_hash: str,
    experiment_start_ts: int,
    observations: Sequence[ReaderMetricObservation],
    config: CupedPolicyConfig,
    enforce_pre_period_guard: bool = True,
) -> CupedEstimateResult:
    """Compute pooled CUPED treatment lift with optional strict pre-period leakage guard."""
    if enforce_pre_period_guard:
        clean_rows, audit = partition_strict_pre_period(
            observations=observations,
            experiment_start_ts=experiment_start_ts,
            reject_on_leakage=config.reject_on_leakage,
        )
    else:
        clean_rows = [
            row
            for row in observations
            if math.isfinite(row.pre_covariate_x) and math.isfinite(row.outcome_y)
        ]
        audit = LeakageAuditSummary(
            total_input_rows=len(observations),
            clean_pre_period_rows=len(clean_rows),
            leaked_rows_blocked=0,
            invalid_rows_dropped=len(observations) - len(clean_rows),
            leaked_reader_ids=(),
        )

    control_rows = [r for r in clean_rows if not r.is_treatment]
    treat_rows = [r for r in clean_rows if r.is_treatment]
    n_c = len(control_rows)
    n_t = len(treat_rows)

    if n_c < max(2, config.min_arm_samples) or n_t < max(2, config.min_arm_samples):
        return CupedEstimateResult(
            channel_id=channel_id,
            edition=edition,
            config_hash=config_hash,
            experiment_start_ts=experiment_start_ts,
            status="INSUFFICIENT_SAMPLES",
            control_n=n_c,
            treatment_n=n_t,
            raw_control_mean=None,
            raw_treatment_mean=None,
            raw_lift=None,
            raw_se=None,
            cuped_theta=0.0,
            cuped_control_mean=None,
            cuped_treatment_mean=None,
            cuped_lift=None,
            cuped_se=None,
            variance_reduction_ratio=0.0,
            z_score=None,
            ci_lower=None,
            ci_upper=None,
            statistically_significant=False,
            leakage_audit=audit,
        )

    control_y = [r.outcome_y for r in control_rows]
    treat_y = [r.outcome_y for r in treat_rows]
    raw_c_mean, raw_c_var = _welford_univariate(control_y)
    raw_t_mean, raw_t_var = _welford_univariate(treat_y)
    raw_lift = raw_t_mean - raw_c_mean
    raw_se = math.sqrt((raw_c_var / n_c) + (raw_t_var / n_t))

    pooled_x = [r.pre_covariate_x for r in clean_rows]
    pooled_y = [r.outcome_y for r in clean_rows]
    moments = bivariate_welford_moments(pooled_x, pooled_y)
    pooled_mean_x = moments["mean_x"]
    if moments["var_x"] >= config.min_covariate_variance:
        theta = moments["cov_xy"] / moments["var_x"]
    else:
        theta = 0.0

    control_adj = [r.outcome_y - theta * (r.pre_covariate_x - pooled_mean_x) for r in control_rows]
    treat_adj = [r.outcome_y - theta * (r.pre_covariate_x - pooled_mean_x) for r in treat_rows]
    cuped_c_mean, cuped_c_var = _welford_univariate(control_adj)
    cuped_t_mean, cuped_t_var = _welford_univariate(treat_adj)
    cuped_lift = cuped_t_mean - cuped_c_mean
    cuped_se = math.sqrt((cuped_c_var / n_c) + (cuped_t_var / n_t))

    raw_se_sq = (raw_c_var / n_c) + (raw_t_var / n_t)
    cuped_se_sq = (cuped_c_var / n_c) + (cuped_t_var / n_t)
    if raw_se_sq > 1e-18:
        vrr = max(0.0, 1.0 - (cuped_se_sq / raw_se_sq))
    else:
        vrr = 0.0

    if cuped_se > 1e-15:
        z_score = cuped_lift / cuped_se
    else:
        z_score = 0.0
    margin = config.confidence_z * cuped_se
    ci_lower = cuped_lift - margin
    ci_upper = cuped_lift + margin
    significant = (ci_lower > 0.0) or (ci_upper < 0.0)

    status = "COMPLETED_WITH_LEAKAGE_QUARANTINED" if audit.leaked_rows_blocked > 0 else "COMPLETED"
    return CupedEstimateResult(
        channel_id=channel_id,
        edition=edition,
        config_hash=config_hash,
        experiment_start_ts=experiment_start_ts,
        status=status,
        control_n=n_c,
        treatment_n=n_t,
        raw_control_mean=raw_c_mean,
        raw_treatment_mean=raw_t_mean,
        raw_lift=raw_lift,
        raw_se=raw_se,
        cuped_theta=theta,
        cuped_control_mean=cuped_c_mean,
        cuped_treatment_mean=cuped_t_mean,
        cuped_lift=cuped_lift,
        cuped_se=cuped_se,
        variance_reduction_ratio=vrr,
        z_score=z_score,
        ci_lower=ci_lower,
        ci_upper=ci_upper,
        statistically_significant=significant,
        leakage_audit=audit,
    )
