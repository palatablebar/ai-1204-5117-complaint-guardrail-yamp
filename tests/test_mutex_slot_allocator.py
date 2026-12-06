"""Unit tests for M2 mutex_slot_allocator."""

from __future__ import annotations

import unittest

from news_ab_sentinel.mutex_slot_allocator import (
    CampaignSlotProposal,
    MutexConflictError,
    MutexSlotAllocatorService,
    MutexSlotBand,
    StaleRoutingCacheError,
)


class TestMutexSlotAllocator(unittest.TestCase):
    """Verify zero-overlap slot bounds, half-open time-window conflict detection, and cache guard."""

    def setUp(self) -> None:
        self.allocator = MutexSlotAllocatorService(default_total_slots=10000)

    def test_mutex_slot_and_window_conflict_rejection(self) -> None:
        """Simultaneous overlap in slot range and active time window is rejected."""
        proposals = [
            CampaignSlotProposal(
                campaign_id="camp_alpha",
                strategy_name="push_v1",
                start_ts=1765000000,
                end_ts=1765003600,
                fixed_slot_start=0,
                fixed_slot_end=5000,
            ),
            CampaignSlotProposal(
                campaign_id="camp_beta",
                strategy_name="push_v2",
                start_ts=1765001800,
                end_ts=1765005400,
                fixed_slot_start=4500,
                fixed_slot_end=8000,
            ),
        ]
        with self.assertRaises(MutexConflictError) as ctx:
            self.allocator.build_verified_snapshot("flash_tech", proposals)
        self.assertEqual(len(ctx.exception.conflicts), 1)
        conflict = ctx.exception.conflicts[0]
        self.assertEqual(conflict.overlap_slot_start, 4500)
        self.assertEqual(conflict.overlap_slot_end, 5000)
        self.assertEqual(conflict.overlap_window_start, 1765001800)
        self.assertEqual(conflict.overlap_window_end, 1765003600)

    def test_touching_half_open_boundaries_are_allowed(self) -> None:
        """Half-open boundaries [0, 5000) & [5000, 10000) and back-to-back windows do not collide."""
        proposals = [
            CampaignSlotProposal(
                campaign_id="morning_a",
                strategy_name="v1",
                start_ts=1000,
                end_ts=2000,
                fixed_slot_start=0,
                fixed_slot_end=5000,
            ),
            CampaignSlotProposal(
                campaign_id="morning_b",
                strategy_name="v2",
                start_ts=1000,
                end_ts=2000,
                fixed_slot_start=5000,
                fixed_slot_end=10000,
            ),
            CampaignSlotProposal(
                campaign_id="afternoon_full",
                strategy_name="v3",
                start_ts=2000,
                end_ts=3000,
                fixed_slot_start=0,
                fixed_slot_end=10000,
            ),
        ]
        snap = self.allocator.build_verified_snapshot("flash_world", proposals)
        self.assertTrue(snap.zero_overlap_verified)
        self.assertEqual(len(snap.bands), 3)
        self.assertEqual(snap.allocated_slot_sum, 10000)

    def test_mixed_fixed_and_weight_auto_packing(self) -> None:
        """Weight-based proposals pack cleanly into remaining free gaps around fixed holdback slots."""
        proposals = [
            CampaignSlotProposal(
                campaign_id="fixed_holdback",
                strategy_name="safe_v0",
                start_ts=1000,
                end_ts=5000,
                fixed_slot_start=0,
                fixed_slot_end=2000,
                is_holdback=True,
            ),
            CampaignSlotProposal(
                campaign_id="auto_var_a",
                strategy_name="ranker_a",
                start_ts=1000,
                end_ts=5000,
                weight=0.25,
            ),
            CampaignSlotProposal(
                campaign_id="auto_var_b",
                strategy_name="ranker_b",
                start_ts=1000,
                end_ts=5000,
                weight=0.75,
            ),
        ]
        snap = self.allocator.build_verified_snapshot("flash_auto", proposals, total_slots=10000)
        by_id = {b.campaign_id: b for b in snap.bands}
        self.assertEqual(by_id["fixed_holdback"].slot_count, 2000)
        self.assertEqual(by_id["auto_var_a"].slot_count, 2000)
        self.assertEqual(by_id["auto_var_b"].slot_count, 6000)
        self.assertEqual(snap.allocated_slot_sum, 10000)

    def test_rejects_reversed_window_and_out_of_bounds_slots(self) -> None:
        """Reversed time windows and out-of-range slot bounds fail validation immediately."""
        bad_win = [
            CampaignSlotProposal("bad_w", "v1", start_ts=5000, end_ts=5000, fixed_slot_start=0, fixed_slot_end=100)
        ]
        with self.assertRaises(ValueError):
            self.allocator.build_verified_snapshot("ch_err", bad_win)

        bad_slot = [
            MutexSlotBand("oob", "v1", slot_start=9000, slot_end=10500, start_ts=100, end_ts=200)
        ]
        with self.assertRaises(ValueError):
            self.allocator.inspect_conflicts(bad_slot, total_slots=10000)

    def test_duplicate_campaign_in_overlapping_window_flagged(self) -> None:
        """Same campaign_id appearing twice in an overlapping window is flagged as a conflict."""
        bands = [
            MutexSlotBand("dup_camp", "v1", slot_start=0, slot_end=1000, start_ts=100, end_ts=300),
            MutexSlotBand("dup_camp", "v1", slot_start=2000, slot_end=3000, start_ts=200, end_ts=400),
        ]
        conflicts = self.allocator.inspect_conflicts(bands, total_slots=10000)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0].reason, "duplicate_campaign_in_overlapping_window")

    def test_routing_cache_enforces_edition_and_hash_freshness(self) -> None:
        """Routing rejects stale edition or stale config_hash after cache rebinding."""
        snap = self.allocator.build_verified_snapshot(
            "flash_news",
            [CampaignSlotProposal("c1", "strat_1", 100, 500, weight=1.0)],
        )
        self.allocator.bind_snapshot_cache(snap, edition=1, config_hash="hash_v1")
        routed = self.allocator.route_reader_in_channel(
            "flash_news", "rdr_1", at_ts=200, expected_edition=1, expected_config_hash="hash_v1"
        )
        self.assertEqual(routed["campaign_id"], "c1")

        self.allocator.bind_snapshot_cache(snap, edition=2, config_hash="hash_v2")
        with self.assertRaises(StaleRoutingCacheError):
            self.allocator.route_reader_in_channel(
                "flash_news", "rdr_1", at_ts=200, expected_config_hash="hash_v1"
            )
        stats = self.allocator.get_cache_stats("flash_news")
        self.assertEqual(stats["eviction_count"], 1)
        self.assertEqual(stats["edition"], 2)


if __name__ == "__main__":
    unittest.main()
