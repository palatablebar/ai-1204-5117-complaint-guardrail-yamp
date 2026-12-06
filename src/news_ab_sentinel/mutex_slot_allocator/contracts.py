"""Public contracts for M2 mutually exclusive traffic slot allocation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class MutexConflictError(ValueError):
    """Raised when push campaigns collide in both active time window and traffic slot range."""

    def __init__(self, message: str, conflicts: tuple["SlotOverlapConflict", ...] = ()) -> None:
        self.conflicts = conflicts
        super().__init__(message)


class StaleRoutingCacheError(RuntimeError):
    """Raised when a routing request references an evicted edition or stale config digest."""

    def __init__(
        self,
        channel_id: str,
        requested_hash: str | None,
        active_hash: str | None,
        requested_edition: int | None = None,
        active_edition: int | None = None,
    ) -> None:
        self.channel_id = channel_id
        self.requested_hash = requested_hash
        self.active_hash = active_hash
        self.requested_edition = requested_edition
        self.active_edition = active_edition
        super().__init__(
            f"Stale routing cache reference for channel '{channel_id}': "
            f"requested edition={requested_edition} hash={requested_hash}, "
            f"active edition={active_edition} hash={active_hash}"
        )


@dataclass(frozen=True)
class CampaignSlotProposal:
    """Proposed traffic slot reservation for a news flash push campaign."""

    campaign_id: str
    strategy_name: str
    start_ts: int
    end_ts: int
    weight: float = 0.0
    fixed_slot_start: int | None = None
    fixed_slot_end: int | None = None
    is_holdback: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "campaign_id": self.campaign_id,
            "strategy_name": self.strategy_name,
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "weight": self.weight,
            "fixed_slot_start": self.fixed_slot_start,
            "fixed_slot_end": self.fixed_slot_end,
            "is_holdback": self.is_holdback,
        }


@dataclass(frozen=True)
class MutexSlotBand:
    """Committed non-overlapping half-open slot band [slot_start, slot_end) in a time window."""

    campaign_id: str
    strategy_name: str
    slot_start: int
    slot_end: int
    start_ts: int
    end_ts: int
    is_holdback: bool = False

    @property
    def slot_count(self) -> int:
        return self.slot_end - self.slot_start

    def active_at(self, query_ts: int) -> bool:
        return self.start_ts <= query_ts < self.end_ts

    def to_dict(self) -> dict[str, Any]:
        return {
            "campaign_id": self.campaign_id,
            "strategy_name": self.strategy_name,
            "slot_start": self.slot_start,
            "slot_end": self.slot_end,
            "slot_count": self.slot_count,
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "is_holdback": self.is_holdback,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "MutexSlotBand":
        return cls(
            campaign_id=str(raw["campaign_id"]),
            strategy_name=str(raw["strategy_name"]),
            slot_start=int(raw["slot_start"]),
            slot_end=int(raw["slot_end"]),
            start_ts=int(raw["start_ts"]),
            end_ts=int(raw["end_ts"]),
            is_holdback=bool(raw.get("is_holdback", False)),
        )


@dataclass(frozen=True)
class SlotOverlapConflict:
    """Detailed collision record between two mutually exclusive push campaigns."""

    campaign_a: str
    campaign_b: str
    overlap_slot_start: int
    overlap_slot_end: int
    overlap_window_start: int
    overlap_window_end: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "campaign_a": self.campaign_a,
            "campaign_b": self.campaign_b,
            "overlap_slot_start": self.overlap_slot_start,
            "overlap_slot_end": self.overlap_slot_end,
            "overlap_window_start": self.overlap_window_start,
            "overlap_window_end": self.overlap_window_end,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ChannelMutexSnapshot:
    """Verified zero-overlap slot layout for a news flash push channel."""

    channel_id: str
    total_slots: int
    layer_salt: str
    fallback_strategy: str
    bands: tuple[MutexSlotBand, ...]
    edition: int = 0
    config_hash: str = ""
    zero_overlap_verified: bool = True
    allocated_slot_sum: int = 0
    unallocated_slots: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel_id": self.channel_id,
            "total_slots": self.total_slots,
            "layer_salt": self.layer_salt,
            "fallback_strategy": self.fallback_strategy,
            "edition": self.edition,
            "config_hash": self.config_hash,
            "zero_overlap_verified": self.zero_overlap_verified,
            "allocated_slot_sum": self.allocated_slot_sum,
            "unallocated_slots": self.unallocated_slots,
            "bands": [b.to_dict() for b in self.bands],
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ChannelMutexSnapshot":
        bands = tuple(MutexSlotBand.from_dict(item) for item in raw.get("bands", []))
        return cls(
            channel_id=str(raw["channel_id"]),
            total_slots=int(raw["total_slots"]),
            layer_salt=str(raw["layer_salt"]),
            fallback_strategy=str(raw["fallback_strategy"]),
            bands=bands,
            edition=int(raw.get("edition", 0)),
            config_hash=str(raw.get("config_hash", "")),
            zero_overlap_verified=bool(raw.get("zero_overlap_verified", True)),
            allocated_slot_sum=int(raw.get("allocated_slot_sum", 0)),
            unallocated_slots=int(raw.get("unallocated_slots", 0)),
            metadata=dict(raw.get("metadata", {})),
        )
