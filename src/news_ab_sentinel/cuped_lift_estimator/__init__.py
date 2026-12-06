"""M5: Strict pre-experiment covariate CUPED variance-reduced lift estimator."""

from .contracts import (
    CovariateLeakageError,
    CupedEstimateResult,
    CupedPolicyConfig,
    LeakageAuditSummary,
    ReaderMetricObservation,
)
from .service import CupedLiftEstimatorService

__all__ = [
    "CovariateLeakageError",
    "CupedEstimateResult",
    "CupedLiftEstimatorService",
    "CupedPolicyConfig",
    "LeakageAuditSummary",
    "ReaderMetricObservation",
]
