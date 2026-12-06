"""M1: Deterministic reader bucketing, largest-remainder quota allocation, and log-prob weighting."""

from .contracts import (
    BucketDistributionSummary,
    LogitWeightResult,
    QuotaRequest,
    ReaderRoutingDecision,
    SlotQuotaAllocation,
    SlotRangeSpec,
)
from .service import ReaderBucketAssignService

__all__ = [
    "BucketDistributionSummary",
    "LogitWeightResult",
    "QuotaRequest",
    "ReaderBucketAssignService",
    "ReaderRoutingDecision",
    "SlotQuotaAllocation",
    "SlotRangeSpec",
]
