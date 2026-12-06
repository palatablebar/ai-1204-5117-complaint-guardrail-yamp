"""Unit tests for M3 campaign_version_ctl."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from news_ab_sentinel.campaign_version_ctl import (
    CampaignVersionControlService,
    StaleEditionConflictError,
)
from news_ab_sentinel.core import PushWalStore
from news_ab_sentinel.mutex_slot_allocator import (
    CampaignSlotProposal,
    MutexSlotAllocatorService,
    StaleRoutingCacheError,
)


class TestCampaignVersionCtl(unittest.TestCase):
    """Verify SQLite WAL optimistic locking, edition history, and digest-driven cache invalidation."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_m3_wal_")
        self.db_path = Path(self._tmp.name) / "editions.db"
        self.wal = PushWalStore(self.db_path)
        self.allocator = MutexSlotAllocatorService(default_total_slots=10000)
        self.ctl = CampaignVersionControlService(wal_store=self.wal, slot_allocator=self.allocator)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_wal_journal_mode_enabled_on_disk(self) -> None:
        """SQLite file database activates WAL journal mode."""
        self.assertEqual(self.wal.journal_mode(), "wal")

    def test_optimistic_lock_rejects_stale_edition(self) -> None:
        """Concurrent writer with outdated expected_edition raises StaleEditionConflictError."""
        v1_props = [
            CampaignSlotProposal("ctrl", "safe_v0", 1000, 5000, weight=0.5, is_holdback=True),
            CampaignSlotProposal("exp_a", "title_v1", 1000, 5000, weight=0.5),
        ]
        r1 = self.ctl.commit_allocation("flash_home", v1_props, expected_edition=0, reason="init")
        self.assertEqual(r1.record.edition, 1)

        v2_props = [
            CampaignSlotProposal("ctrl", "safe_v0", 1000, 5000, weight=0.7, is_holdback=True),
            CampaignSlotProposal("exp_a", "title_v1", 1000, 5000, weight=0.3),
        ]
        r2 = self.ctl.commit_allocation("flash_home", v2_props, expected_edition=1, reason="rebalance")
        self.assertEqual(r2.record.edition, 2)

        # Stale writer still holds expected_edition=1 -> MUST fail without overwriting edition 2
        stale_props = [
            CampaignSlotProposal("ctrl", "safe_v0", 1000, 5000, weight=0.1, is_holdback=True),
            CampaignSlotProposal("exp_b", "rogue_v9", 1000, 5000, weight=0.9),
        ]
        with self.assertRaises(StaleEditionConflictError) as ctx:
            self.ctl.commit_allocation("flash_home", stale_props, expected_edition=1, reason="stale_write")
        self.assertEqual(ctx.exception.expected_edition, 1)
        self.assertEqual(ctx.exception.actual_edition, 2)

        current = self.ctl.get_current_edition("flash_home")
        self.assertIsNotNone(current)
        self.assertEqual(current.edition, 2)
        self.assertEqual(current.config_hash, r2.record.config_hash)

    def test_config_hash_change_evicts_stale_cache(self) -> None:
        """Committing a new edition changes config_hash and evicts stale M2 routing cache."""
        p1 = [
            CampaignSlotProposal("ctrl", "safe_v0", 1000, 5000, weight=0.5),
            CampaignSlotProposal("exp_a", "rank_v1", 1000, 5000, weight=0.5),
        ]
        r1 = self.ctl.commit_allocation("flash_cache", p1, expected_edition=0)
        old_hash = r1.record.config_hash

        # Route succeeds with active digest
        hit = self.allocator.route_reader_in_channel(
            "flash_cache", "reader_01", at_ts=2000, expected_config_hash=old_hash
        )
        self.assertEqual(hit["edition"], 1)

        # Advance to edition 2 with altered traffic share
        p2 = [
            CampaignSlotProposal("ctrl", "safe_v0", 1000, 5000, weight=0.8),
            CampaignSlotProposal("exp_b", "rank_v2", 1000, 5000, weight=0.2),
        ]
        r2 = self.ctl.commit_allocation("flash_cache", p2, expected_edition=1)
        self.assertNotEqual(old_hash, r2.record.config_hash)
        self.assertTrue(r2.invalidation.invalidated)
        self.assertEqual(r2.invalidation.evicted_config_hash, old_hash)

        # Stale caller using old_hash MUST be rejected instead of hitting stale cache
        with self.assertRaises(StaleRoutingCacheError):
            self.allocator.route_reader_in_channel(
                "flash_cache", "reader_01", at_ts=2000, expected_config_hash=old_hash
            )
        # Fresh caller using new hash succeeds
        fresh_hit = self.allocator.route_reader_in_channel(
            "flash_cache", "reader_01", at_ts=2000, expected_config_hash=r2.record.config_hash
        )
        self.assertEqual(fresh_hit["edition"], 2)

    def test_edition_diff_tracks_added_removed_modified_campaigns(self) -> None:
        """EditionCommitReceipt accurately captures campaign additions, removals, and slot changes."""
        r1 = self.ctl.commit_allocation(
            "flash_diff",
            [
                CampaignSlotProposal("c_keep", "s0", 100, 500, fixed_slot_start=0, fixed_slot_end=5000),
                CampaignSlotProposal("c_drop", "s1", 100, 500, fixed_slot_start=5000, fixed_slot_end=10000),
            ],
            expected_edition=0,
        )
        self.assertEqual(r1.diff.added_campaigns, ("c_drop", "c_keep"))

        r2 = self.ctl.commit_allocation(
            "flash_diff",
            [
                CampaignSlotProposal("c_keep", "s0", 100, 500, fixed_slot_start=0, fixed_slot_end=7000),
                CampaignSlotProposal("c_new", "s2", 100, 500, fixed_slot_start=7000, fixed_slot_end=10000),
            ],
            expected_edition=1,
        )
        self.assertTrue(r2.diff.hash_changed)
        self.assertEqual(r2.diff.added_campaigns, ("c_new",))
        self.assertEqual(r2.diff.removed_campaigns, ("c_drop",))
        self.assertEqual(r2.diff.modified_campaigns, ("c_keep",))

    def test_rollback_commit_sets_rolled_back_status_and_full_fallback(self) -> None:
        """Rollback commit writes a 100% fallback band and updates WAL edition status."""
        self.ctl.commit_allocation(
            "flash_rb",
            [CampaignSlotProposal("risky_exp", "burst_v9", 100, 500, weight=1.0)],
            expected_edition=0,
        )
        rb = self.ctl.commit_rollback_to_fallback(
            channel_id="flash_rb",
            expected_edition=1,
            start_ts=100,
            end_ts=500,
            fallback_strategy="editorial_digest_safe_v0",
        )
        self.assertEqual(rb.record.edition, 2)
        self.assertEqual(rb.record.status, "ROLLED_BACK")
        self.assertEqual(rb.record.active_strategy, "editorial_digest_safe_v0")
        route = self.allocator.route_reader_in_channel("flash_rb", "rdr_99", at_ts=250)
        self.assertEqual(route["strategy_name"], "editorial_digest_safe_v0")

    def test_reload_cache_from_wal_after_cold_restart(self) -> None:
        """Cold service restart hydrates M2 routing cache cleanly from SQLite WAL."""
        r1 = self.ctl.commit_allocation(
            "flash_restart",
            [CampaignSlotProposal("exp_persist", "v1", 100, 500, weight=1.0)],
            expected_edition=0,
        )
        fresh_alloc = MutexSlotAllocatorService(default_total_slots=10000)
        fresh_ctl = CampaignVersionControlService(wal_store=self.wal, slot_allocator=fresh_alloc)
        self.assertIsNone(fresh_alloc.get_cached_snapshot("flash_restart"))

        reloaded = fresh_ctl.reload_cache_from_wal("flash_restart")
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded.config_hash, r1.record.config_hash)
        routed = fresh_alloc.route_reader_in_channel("flash_restart", "rdr_7", at_ts=200)
        self.assertEqual(routed["campaign_id"], "exp_persist")


if __name__ == "__main__":
    unittest.main()
