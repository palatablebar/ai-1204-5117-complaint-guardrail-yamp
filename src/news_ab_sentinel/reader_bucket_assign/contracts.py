"""Public data contracts for M1 reader bucket routing and quota allocation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class QuotaRequest:
    """Requested traffic share for a push experiment or holdback arm."""

    arm_id: str
    weight: float
    logit_score: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "weight": self.weight,
            "logit_score": self.logit_score,
        }


@dataclass(frozen=True)
class SlotRangeSpec:
    """Half-open integer bucket interval [slot_start, slot_end)."""

    arm_id: str
    slot_start: int
    slot_end: int

    @property
    def slot_count(self) -> int:
        return self.slot_end - self.slot_start

    def contains(self, slot: int) -> bool:
        return self.slot_start <= slot < self.slot_end

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "slot_start": self.slot_start,
            "slot_end": self.slot_end,
            "slot_count": self.slot_count,
        }


@dataclass(frozen=True)
class LogitWeightResult:
    """Numerically stable log-probability and normalized probability distribution."""

    log_normalizer: float
    probabilities: dict[str, float]
    log_probabilities: dict[str, float]
    max_logit: float
    min_logit: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "log_normalizer": self.log_normalizer,
            "probabilities": dict(self.probabilities),
            "log_probabilities": dict(self.log_probabilities),
            "max_logit": self.max_logit,
            "min_logit": self.min_logit,
        }


@dataclass(frozen=True)
class SlotQuotaAllocation:
    """Conserved integer slot allocation across arms using largest-remainder apportionment."""

    total_slots: int
    allocated_slots: dict[str, int]
    exact_quotas: dict[str, float]
    remainders: dict[str, float]
    ranges: tuple[SlotRangeSpec, ...]
    conservation_delta: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_slots": self.total_slots,
            "allocated_slots": dict(self.allocated_slots),
            "exact_quotas": {k: round(v, 6) for k, v in self.exact_quotas.items()},
            "remainders": {k: round(v, 6) for k, v in self.remainders.items()},
            "ranges": [item.to_dict() for item in self.ranges],
            "conservation_delta": self.conservation_delta,
        }


@dataclass(frozen=True)
class ReaderRoutingDecision:
    """Deterministic bucket routing result for a single reader."""

    reader_id: str
    channel_id: str
    bucket_slot: int
    assigned_arm_id: str
    total_slots: int
    layer_salt: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "reader_id": self.reader_id,
            "channel_id": self.channel_id,
            "bucket_slot": self.bucket_slot,
            "assigned_arm_id": self.assigned_arm_id,
            "total_slots": self.total_slots,
            "layer_salt": self.layer_salt,
        }


@dataclass(frozen=True)
class BucketDistributionSummary:
    """Batch routing empirical distribution and SRM chi-square diagnostic."""

    channel_id: str
    total_readers: int
    arm_counts: dict[str, int]
    expected_shares: dict[str, float]
    chi_square_stat: float
    srm_suspected: bool
    decisions: tuple[ReaderRoutingDecision, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel_id": self.channel_id,
            "total_readers": self.total_readers,
            "arm_counts": dict(self.arm_counts),
            "expected_shares": {k: round(v, 6) for k, v in self.expected_shares.items()},
            "chi_square_stat": round(self.chi_square_stat, 6),
            "srm_suspected": self.srm_suspected,
            "sample_decisions": [d.to_dict() for d in self.decisions[:10]],
        }
