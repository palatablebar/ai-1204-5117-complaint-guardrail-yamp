"""Service facade for M2 mutex slot allocation and edition-aware routing cache."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from news_ab_sentinel.reader_bucket_assign.contracts import ReaderRoutingDecision, SlotRangeSpec
from news_ab_sentinel.reader_bucket_assign.service import ReaderBucketAssignService

from .contracts import (
    CampaignSlotProposal,
    ChannelMutexSnapshot,
    MutexSlotBand,
    SlotOverlapConflict,
    StaleRoutingCacheError,
)
from .slot_engine import (
    detect_mutex_conflicts,
    materialize_proposals_to_bands,
    verify_zero_overlap_sweepline,
)


@dataclass
class _CachedChannelEntry:
    edition: int
    config_hash: str
    snapshot: ChannelMutexSnapshot
    hits: int = 0


class MutexSlotAllocatorService:
    """Manages zero-overlap channel slot allocations and config-hash-keyed routing caches."""

    def __init__(
        self,
        bucket_service: ReaderBucketAssignService | None = None,
        default_total_slots: int = 10000,
        default_salt: str = "news-flash-layer-salt-2026",
        default_fallback_strategy: str = "editorial_digest_safe_v0",
    ) -> None:
        self.bucket_service = bucket_service or ReaderBucketAssignService(
            default_total_slots=default_total_slots,
            default_salt=default_salt,
        )
        self.default_total_slots = default_total_slots
        self.default_salt = default_salt
        self.default_fallback_strategy = default_fallback_strategy
        self._cache: dict[str, _CachedChannelEntry] = {}
        self._eviction_log: list[dict[str, Any]] = []

    def inspect_conflicts(
        self,
        bands: Sequence[MutexSlotBand],
        total_slots: int | None = None,
    ) -> tuple[SlotOverlapConflict, ...]:
        """Inspect a band layout for slot/time-window collisions without mutating state."""
        slots = self.default_total_slots if total_slots is None else total_slots
        return detect_mutex_conflicts(bands, slots)

    def build_verified_snapshot(
        self,
        channel_id: str,
        proposals: Sequence[CampaignSlotProposal],
        total_slots: int | None = None,
        layer_salt: str | None = None,
        fallback_strategy: str | None = None,
        edition: int = 0,
        config_hash: str = "",
    ) -> ChannelMutexSnapshot:
        """Allocate and strictly verify zero-overlap slot bands for a news push channel."""
        if not channel_id or not channel_id.strip():
            raise ValueError("channel_id must be non-empty")
        slots = self.default_total_slots if total_slots is None else total_slots
        salt = self.default_salt if layer_salt is None else layer_salt
        fallback = self.default_fallback_strategy if fallback_strategy is None else fallback_strategy

        bands = materialize_proposals_to_bands(proposals, slots, self.bucket_service)
        sweep_stats = verify_zero_overlap_sweepline(bands, slots)
        peak_allocated = sweep_stats["peak_allocated_slots"]
        return ChannelMutexSnapshot(
            channel_id=channel_id,
            total_slots=slots,
            layer_salt=salt,
            fallback_strategy=fallback,
            bands=bands,
            edition=edition,
            config_hash=config_hash,
            zero_overlap_verified=True,
            allocated_slot_sum=peak_allocated,
            unallocated_slots=slots - peak_allocated,
            metadata=sweep_stats,
        )

    def build_fallback_snapshot(
        self,
        channel_id: str,
        start_ts: int,
        end_ts: int,
        total_slots: int | None = None,
        layer_salt: str | None = None,
        fallback_strategy: str | None = None,
        edition: int = 0,
        config_hash: str = "",
    ) -> ChannelMutexSnapshot:
        """Build a full-traffic 100% fallback snapshot used during kill-switch rollback."""
        slots = self.default_total_slots if total_slots is None else total_slots
        fallback = self.default_fallback_strategy if fallback_strategy is None else fallback_strategy
        fallback_band = CampaignSlotProposal(
            campaign_id=f"{channel_id}_safe_fallback",
            strategy_name=fallback,
            start_ts=start_ts,
            end_ts=end_ts,
            fixed_slot_start=0,
            fixed_slot_end=slots,
            is_holdback=True,
        )
        return self.build_verified_snapshot(
            channel_id=channel_id,
            proposals=(fallback_band,),
            total_slots=slots,
            layer_salt=layer_salt,
            fallback_strategy=fallback,
            edition=edition,
            config_hash=config_hash,
        )

    def bind_snapshot_cache(self, snapshot: ChannelMutexSnapshot, edition: int, config_hash: str) -> dict[str, Any]:
        """Bind a newly committed WAL edition snapshot into routing cache, evicting any prior digest."""
        verify_zero_overlap_sweepline(snapshot.bands, snapshot.total_slots)
        previous = self._cache.get(snapshot.channel_id)
        evicted_hash = None
        evicted_edition = None
        if previous is not None and (
            previous.edition != edition or previous.config_hash != config_hash
        ):
            evicted_hash = previous.config_hash
            evicted_edition = previous.edition
            self._eviction_log.append(
                {
                    "channel_id": snapshot.channel_id,
                    "evicted_edition": evicted_edition,
                    "evicted_config_hash": evicted_hash,
                    "new_edition": edition,
                    "new_config_hash": config_hash,
                }
            )
        rebound = ChannelMutexSnapshot(
            channel_id=snapshot.channel_id,
            total_slots=snapshot.total_slots,
            layer_salt=snapshot.layer_salt,
            fallback_strategy=snapshot.fallback_strategy,
            bands=snapshot.bands,
            edition=edition,
            config_hash=config_hash,
            zero_overlap_verified=True,
            allocated_slot_sum=snapshot.allocated_slot_sum,
            unallocated_slots=snapshot.unallocated_slots,
            metadata=dict(snapshot.metadata),
        )
        self._cache[snapshot.channel_id] = _CachedChannelEntry(
            edition=edition,
            config_hash=config_hash,
            snapshot=rebound,
            hits=0,
        )
        return {
            "channel_id": snapshot.channel_id,
            "active_edition": edition,
            "active_config_hash": config_hash,
            "evicted_edition": evicted_edition,
            "evicted_config_hash": evicted_hash,
        }

    def evict_channel_cache(self, channel_id: str, reason: str = "manual_eviction") -> bool:
        """Explicitly drop a channel's cached routing table."""
        previous = self._cache.pop(channel_id, None)
        if previous is None:
            return False
        self._eviction_log.append(
            {
                "channel_id": channel_id,
                "evicted_edition": previous.edition,
                "evicted_config_hash": previous.config_hash,
                "reason": reason,
            }
        )
        return True

    def get_cached_snapshot(self, channel_id: str) -> ChannelMutexSnapshot | None:
        entry = self._cache.get(channel_id)
        return entry.snapshot if entry is not None else None

    def get_cache_stats(self, channel_id: str | None = None) -> dict[str, Any]:
        """Return cache state and eviction history for observability and cache-invalidation proofs."""
        if channel_id:
            entry = self._cache.get(channel_id)
            evictions = [e for e in self._eviction_log if e["channel_id"] == channel_id]
            return {
                "channel_id": channel_id,
                "cached": entry is not None,
                "edition": entry.edition if entry else None,
                "config_hash": entry.config_hash if entry else None,
                "hits": entry.hits if entry else 0,
                "eviction_count": len(evictions),
                "evictions": evictions,
            }
        return {
            "cached_channels": sorted(self._cache.keys()),
            "total_evictions": len(self._eviction_log),
            "evictions": list(self._eviction_log),
        }

    def route_reader_in_channel(
        self,
        channel_id: str,
        reader_id: str,
        at_ts: int,
        expected_edition: int | None = None,
        expected_config_hash: str | None = None,
    ) -> dict[str, Any]:
        """Route a reader under the active cached channel edition while blocking stale config hashes."""
        entry = self._cache.get(channel_id)
        if entry is None:
            raise StaleRoutingCacheError(
                channel_id=channel_id,
                requested_hash=expected_config_hash,
                active_hash=None,
                requested_edition=expected_edition,
                active_edition=None,
            )
        if expected_edition is not None and entry.edition != expected_edition:
            raise StaleRoutingCacheError(
                channel_id=channel_id,
                requested_hash=expected_config_hash,
                active_hash=entry.config_hash,
                requested_edition=expected_edition,
                active_edition=entry.edition,
            )
        if expected_config_hash is not None and entry.config_hash != expected_config_hash:
            raise StaleRoutingCacheError(
                channel_id=channel_id,
                requested_hash=expected_config_hash,
                active_hash=entry.config_hash,
                requested_edition=expected_edition,
                active_edition=entry.edition,
            )

        entry.hits += 1
        snap = entry.snapshot
        active_bands = [b for b in snap.bands if b.active_at(at_ts)]
        slot_ranges = tuple(
            SlotRangeSpec(arm_id=b.campaign_id, slot_start=b.slot_start, slot_end=b.slot_end)
            for b in active_bands
        )
        decision: ReaderRoutingDecision = self.bucket_service.route_reader(
            reader_id=reader_id,
            channel_id=channel_id,
            ranges=slot_ranges,
            total_slots=snap.total_slots,
            layer_salt=snap.layer_salt,
            fallback_arm_id=snap.fallback_strategy,
        )
        strategy_lookup = {b.campaign_id: b.strategy_name for b in active_bands}
        return {
            "reader_id": decision.reader_id,
            "channel_id": channel_id,
            "edition": entry.edition,
            "config_hash": entry.config_hash,
            "bucket_slot": decision.bucket_slot,
            "campaign_id": decision.assigned_arm_id,
            "strategy_name": strategy_lookup.get(decision.assigned_arm_id, snap.fallback_strategy),
            "at_ts": at_ts,
        }
