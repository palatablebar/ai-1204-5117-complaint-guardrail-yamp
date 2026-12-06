"""Unit tests for M6 kill_switch_executor."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from news_ab_sentinel.campaign_version_ctl import CampaignVersionControlService
from news_ab_sentinel.complaint_rate_guard import (
    ComplaintRateGuardService,
    ComplaintStreamFrame,
    GuardrailThresholds,
)
from news_ab_sentinel.core import PushWalStore
from news_ab_sentinel.kill_switch_executor import (
    KillSwitchExecutorService,
    KillSwitchPolicy,
)
from news_ab_sentinel.mutex_slot_allocator import (
    CampaignSlotProposal,
    MutexSlotAllocatorService,
    StaleRoutingCacheError,
)


class TestKillSwitchExecutor(unittest.TestCase):
    """Verify automated negative-complaint rollback, stale-report rejection, and ticket persistence."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_m6_ks_")
        self.wal = PushWalStore(Path(self._tmp.name) / "ks.db")
        self.allocator = MutexSlotAllocatorService(default_total_slots=10000)
        self.version_ctl = CampaignVersionControlService(self.wal, self.allocator)
        self.guard = ComplaintRateGuardService(GuardrailThresholds(min_exposure=200))
        self.policy = KillSwitchPolicy(
            default_fallback_strategy="editorial_digest_safe_v0",
            cooldown_seconds=900,
        )
        self.executor = KillSwitchExecutorService(
            wal_store=self.wal,
            version_ctl=self.version_ctl,
            guard_service=self.guard,
            slot_allocator=self.allocator,
            policy=self.policy,
        )
        self.start_ts = 1765100000
        self.end_ts = 1765114400
        self.init_receipt = self.version_ctl.commit_allocation(
            channel_id="flash_sport",
            proposals=[
                CampaignSlotProposal("ctrl", "editorial_digest_safe_v0", self.start_ts, self.end_ts, weight=0.5, is_holdback=True),
                CampaignSlotProposal("burst_v9", "high_freq_burst_v9", self.start_ts, self.end_ts, weight=0.5),
            ],
            expected_edition=0,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_critical_breach_trips_rollback_evicts_cache_and_persists_ticket(self) -> None:
        """Critical complaint spike commits rollback edition, evicts cache, and writes ticket."""
        old_hash = self.init_receipt.record.config_hash
        frames = [
            ComplaintStreamFrame("ctrl", self.start_ts + 300, 2000, 100, 10, 4),
            ComplaintStreamFrame("burst_v9", self.start_ts + 300, 2000, 520, 60, 40),
        ]
        report, outcome = self.executor.monitor_and_protect(
            channel_id="flash_sport",
            frames=frames,
            window_start_ts=self.start_ts,
            window_end_ts=self.end_ts,
            baseline_campaign_id="ctrl",
            now_ts=self.start_ts + 400,
        )
        self.assertTrue(report.should_trip_kill_switch)
        self.assertTrue(outcome.executed)
        self.assertEqual(outcome.rollback_edition, 2)
        self.assertEqual(outcome.cache_evicted_hash, old_hash)
        self.assertIsNotNone(outcome.ticket)

        # Old config_hash is evicted and rejected by M2 router
        with self.assertRaises(StaleRoutingCacheError):
            self.allocator.route_reader_in_channel(
                "flash_sport", "rdr_10", at_ts=self.start_ts + 500, expected_config_hash=old_hash
            )
        # Active readers now route 100% to safe fallback strategy
        routed = self.allocator.route_reader_in_channel("flash_sport", "rdr_10", at_ts=self.start_ts + 500)
        self.assertEqual(routed["strategy_name"], "editorial_digest_safe_v0")
        self.assertEqual(routed["edition"], 2)

        persisted = self.executor.list_tickets("flash_sport")
        self.assertEqual(len(persisted), 1)
        self.assertEqual(persisted[0].ticket_id, outcome.ticket.ticket_id)

    def test_healthy_stream_does_not_trip_kill_switch(self) -> None:
        """Healthy telemetry keeps experiment edition 1 active with zero tickets."""
        frames = [
            ComplaintStreamFrame("ctrl", self.start_ts + 300, 2000, 120, 10, 3),
            ComplaintStreamFrame("burst_v9", self.start_ts + 300, 2000, 130, 11, 4),
        ]
        _, outcome = self.executor.monitor_and_protect(
            channel_id="flash_sport",
            frames=frames,
            window_start_ts=self.start_ts,
            window_end_ts=self.end_ts,
            baseline_campaign_id="ctrl",
        )
        self.assertFalse(outcome.executed)
        self.assertEqual(outcome.decision.decision_code, "NO_BREACH_HEALTHY")
        self.assertEqual(self.version_ctl.get_current_edition("flash_sport").edition, 1)

    def test_stale_guardrail_report_from_old_edition_is_ignored(self) -> None:
        """A breach report produced against edition 1 cannot trip edition 2."""
        breach_frames = [
            ComplaintStreamFrame("burst_v9", self.start_ts + 300, 2000, 500, 55, 35),
        ]
        stale_report = self.guard.evaluate_for_edition(self.init_receipt.record, breach_frames)
        # Advance channel to edition 2 before the stale report arrives
        self.version_ctl.commit_allocation(
            channel_id="flash_sport",
            proposals=[
                CampaignSlotProposal("ctrl", "editorial_digest_safe_v0", self.start_ts, self.end_ts, weight=0.9),
                CampaignSlotProposal("safe_v10", "tuned_v10", self.start_ts, self.end_ts, weight=0.1),
            ],
            expected_edition=1,
        )
        outcome = self.executor.execute_for_report(stale_report, self.start_ts, self.end_ts)
        self.assertFalse(outcome.executed)
        self.assertEqual(outcome.decision.decision_code, "STALE_REPORT_IGNORED")
        self.assertEqual(self.version_ctl.get_current_edition("flash_sport").edition, 2)

    def test_already_rolled_back_channel_is_idempotent(self) -> None:
        """Re-evaluating breach frames after rollback does not create duplicate rollback editions."""
        bad_frames = [ComplaintStreamFrame("burst_v9", self.start_ts + 300, 2000, 500, 60, 40)]
        _, first = self.executor.monitor_and_protect("flash_sport", bad_frames, self.start_ts, self.end_ts)
        self.assertTrue(first.executed)

        _, second = self.executor.monitor_and_protect("flash_sport", bad_frames, self.start_ts, self.end_ts)
        self.assertFalse(second.executed)
        self.assertEqual(second.decision.decision_code, "ALREADY_ROLLED_BACK")
        self.assertEqual(self.version_ctl.get_current_edition("flash_sport").edition, 2)

    def test_cooldown_suppresses_non_critical_breach_but_allows_critical_override(self) -> None:
        """Non-critical breach inside cooldown is suppressed; critical breach overrides cooldown."""
        # Trip once at t=1000
        crit_frames = [ComplaintStreamFrame("burst_v9", self.start_ts + 300, 2000, 500, 60, 40)]
        _, first = self.executor.monitor_and_protect(
            "flash_sport", crit_frames, self.start_ts, self.end_ts, now_ts=1000
        )
        self.assertTrue(first.executed)

        # Re-open experiment at edition 3
        self.version_ctl.commit_allocation(
            channel_id="flash_sport",
            proposals=[CampaignSlotProposal("retry_v11", "retry_strat", self.start_ts, self.end_ts, weight=1.0)],
            expected_edition=2,
        )
        # Non-critical breach (dismiss rate 0.22 > 0.18, report rate 0.002 safe) within cooldown (t=1100)
        non_crit = [ComplaintStreamFrame("retry_v11", self.start_ts + 600, 2000, 440, 10, 4)]
        _, suppressed = self.executor.monitor_and_protect(
            "flash_sport", non_crit, self.start_ts, self.end_ts, now_ts=1100
        )
        self.assertFalse(suppressed.executed)
        self.assertEqual(suppressed.decision.decision_code, "COOLDOWN_SUPPRESSED")

        # Critical breach at t=1150 overrides cooldown and rolls back to edition 4
        crit_again = [ComplaintStreamFrame("retry_v11", self.start_ts + 650, 2000, 440, 60, 35)]
        _, overridden = self.executor.monitor_and_protect(
            "flash_sport", crit_again, self.start_ts, self.end_ts, now_ts=1150
        )
        self.assertTrue(overridden.executed)
        self.assertEqual(overridden.rollback_edition, 4)

    def test_manual_force_trip_executes_on_healthy_channel(self) -> None:
        """Operator force=True rolls back even when guardrail metrics are healthy."""
        healthy_frames = [ComplaintStreamFrame("ctrl", self.start_ts + 300, 2000, 80, 6, 2)]
        report = self.guard.evaluate_for_edition(self.init_receipt.record, healthy_frames)
        outcome = self.executor.execute_for_report(report, self.start_ts, self.end_ts, force=True)
        self.assertTrue(outcome.executed)
        self.assertEqual(outcome.decision.decision_code, "MANUAL_FORCE_TRIP")
        self.assertEqual(outcome.rollback_edition, 2)

    def test_traffic_skew_suspends_automatic_trip_but_force_still_works(self) -> None:
        """Reach skew annotates and suspends the breaker even for critical-looking complaints."""
        # Expected 50/50 slots, but delivered reach is grossly skewed toward ctrl.
        frames = [
            ComplaintStreamFrame("ctrl", self.start_ts + 300, delivered_count=7800, dismiss_count=90, unsubscribe_count=6, report_count=2),
            ComplaintStreamFrame("burst_v9", self.start_ts + 300, delivered_count=300, dismiss_count=220, unsubscribe_count=25, report_count=18),
        ]
        report, outcome = self.executor.monitor_and_protect(
            channel_id="flash_sport",
            frames=frames,
            window_start_ts=self.start_ts,
            window_end_ts=self.end_ts,
            baseline_campaign_id="ctrl",
            now_ts=self.start_ts + 400,
        )
        self.assertTrue(report.traffic_skew_suspected)
        self.assertTrue(report.kill_switch_suspended)
        self.assertFalse(report.should_trip_kill_switch)
        self.assertFalse(outcome.executed)
        self.assertEqual(outcome.decision.decision_code, "TRAFFIC_SKEW_SUSPENDED")
        # Experiment edition stays active; nothing was rolled back.
        self.assertEqual(self.version_ctl.get_current_edition("flash_sport").edition, 1)

        # An operator can still force a trip manually.
        forced = self.executor.execute_for_report(
            report, self.start_ts, self.end_ts, force=True
        )
        self.assertTrue(forced.executed)
        self.assertEqual(forced.decision.decision_code, "MANUAL_FORCE_TRIP")


if __name__ == "__main__":
    unittest.main()
