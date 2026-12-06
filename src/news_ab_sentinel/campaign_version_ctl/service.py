"""Service facade for M3 campaign edition control and cache invalidation propagation."""

from __future__ import annotations

from typing import Sequence

from news_ab_sentinel.core.push_wal_store import PushWalStore
from news_ab_sentinel.mutex_slot_allocator.contracts import (
    CampaignSlotProposal,
    ChannelMutexSnapshot,
)
from news_ab_sentinel.mutex_slot_allocator.service import MutexSlotAllocatorService

from .contracts import (
    CacheInvalidationEvent,
    ChannelEditionRecord,
    EditionCommitReceipt,
    StaleEditionConflictError,
)
from .edition_ledger import EditionLedgerEngine, diff_edition_payloads


class CampaignVersionControlService:
    """Commits verified mutex snapshots to SQLite WAL and propagates digest invalidations."""

    def __init__(
        self,
        wal_store: PushWalStore,
        slot_allocator: MutexSlotAllocatorService,
    ) -> None:
        self.wal_store = wal_store
        self.slot_allocator = slot_allocator
        self._ledger = EditionLedgerEngine(wal_store)

    def get_current_edition(self, channel_id: str) -> ChannelEditionRecord | None:
        """Read current committed edition for a channel from SQLite WAL."""
        return self._ledger.read_latest(channel_id)

    def get_edition_history(self, channel_id: str) -> list[ChannelEditionRecord]:
        """List chronological WAL edition history for a channel."""
        return self._ledger.read_history(channel_id)

    def commit_allocation(
        self,
        channel_id: str,
        proposals: Sequence[CampaignSlotProposal],
        expected_edition: int,
        total_slots: int | None = None,
        layer_salt: str | None = None,
        fallback_strategy: str | None = None,
        reason: str = "slot_allocation_commit",
    ) -> EditionCommitReceipt:
        """Verify zero-overlap slot bands, CAS-commit in SQLite WAL, and refresh M2 routing cache."""
        snapshot = self.slot_allocator.build_verified_snapshot(
            channel_id=channel_id,
            proposals=proposals,
            total_slots=total_slots,
            layer_salt=layer_salt,
            fallback_strategy=fallback_strategy,
        )
        return self._commit_snapshot_internal(
            snapshot=snapshot,
            expected_edition=expected_edition,
            status="ACTIVE",
            active_strategy="mutex_experiment_layer",
            reason=reason,
        )

    def commit_rollback_to_fallback(
        self,
        channel_id: str,
        expected_edition: int,
        start_ts: int,
        end_ts: int,
        fallback_strategy: str,
        total_slots: int | None = None,
        layer_salt: str | None = None,
        reason: str = "kill_switch_rollback",
    ) -> EditionCommitReceipt:
        """Atomically commit a 100% fallback edition in SQLite WAL and evict prior experiment cache."""
        snapshot = self.slot_allocator.build_fallback_snapshot(
            channel_id=channel_id,
            start_ts=start_ts,
            end_ts=end_ts,
            total_slots=total_slots,
            layer_salt=layer_salt,
            fallback_strategy=fallback_strategy,
        )
        return self._commit_snapshot_internal(
            snapshot=snapshot,
            expected_edition=expected_edition,
            status="ROLLED_BACK",
            active_strategy=fallback_strategy,
            reason=reason,
        )

    def reload_cache_from_wal(self, channel_id: str) -> ChannelEditionRecord | None:
        """Hydrate M2 routing cache from the latest committed WAL edition."""
        record = self._ledger.read_latest(channel_id)
        if record is None:
            return None
        snapshot = ChannelMutexSnapshot.from_dict(record.snapshot_payload)
        self.slot_allocator.bind_snapshot_cache(
            snapshot=snapshot,
            edition=record.edition,
            config_hash=record.config_hash,
        )
        return record

    def assert_fresh_config_hash(self, channel_id: str, config_hash: str) -> ChannelEditionRecord:
        """Ensure caller's config digest still matches the latest WAL edition."""
        current = self._ledger.read_latest(channel_id)
        if current is None:
            raise StaleEditionConflictError(channel_id, expected_edition=1, actual_edition=0)
        if current.config_hash != config_hash:
            raise ValueError(
                f"Stale config_hash for channel '{channel_id}': "
                f"provided={config_hash}, active={current.config_hash} (edition={current.edition})"
            )
        return current

    def _commit_snapshot_internal(
        self,
        snapshot: ChannelMutexSnapshot,
        expected_edition: int,
        status: str,
        active_strategy: str,
        reason: str,
    ) -> EditionCommitReceipt:
        previous, committed = self._ledger.commit_cas(
            channel_id=snapshot.channel_id,
            expected_edition=expected_edition,
            snapshot_dict=snapshot.to_dict(),
            status=status,
            active_strategy=active_strategy,
            reason=reason,
        )
        cache_event = self.slot_allocator.bind_snapshot_cache(
            snapshot=snapshot,
            edition=committed.edition,
            config_hash=committed.config_hash,
        )
        invalidation = CacheInvalidationEvent(
            channel_id=committed.channel_id,
            evicted_edition=cache_event["evicted_edition"],
            evicted_config_hash=cache_event["evicted_config_hash"],
            active_edition=committed.edition,
            active_config_hash=committed.config_hash,
            invalidated=cache_event["evicted_config_hash"] is not None,
        )
        diff = diff_edition_payloads(committed.channel_id, previous, committed)
        return EditionCommitReceipt(record=committed, invalidation=invalidation, diff=diff)
