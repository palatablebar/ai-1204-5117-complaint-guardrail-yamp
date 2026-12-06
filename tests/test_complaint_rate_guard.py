"""Unit tests for M4 complaint_rate_guard."""

from __future__ import annotations

import math
import unittest

from news_ab_sentinel.complaint_rate_guard import (
    ComplaintRateGuardService,
    ComplaintStreamFrame,
    GuardrailStatus,
    GuardrailThresholds,
)


class TestComplaintRateGuard(unittest.TestCase):
    """Verify Welford stable variance, zero-exposure safe semantics, and breach classification."""

    def setUp(self) -> None:
        self.thresholds = GuardrailThresholds(
            max_dismiss_rate=0.18,
            max_unsubscribe_rate=0.015,
            max_report_rate=0.008,
            max_composite_complaint_rate=0.025,
            critical_report_rate=0.012,
            critical_unsubscribe_rate=0.022,
            min_exposure=200,
        )
        self.guard = ComplaintRateGuardService(thresholds=self.thresholds)

    def test_welford_variance_avoids_catastrophic_cancellation(self) -> None:
        """High-offset samples destroy naive E[X^2]-E[X]^2, while Welford stays exact."""
        offset = 1e9
        samples = [offset + 1.0, offset + 2.0, offset + 3.0, offset + 4.0, offset + 5.0]

        # Anti-naive counterexample: textbook one-pass sum_sq - mean^2 loses precision at 1e9 offset
        n = len(samples)
        naive_mean = sum(samples) / n
        naive_var = (sum(x * x for x in samples) - n * naive_mean * naive_mean) / (n - 1)
        self.assertGreater(abs(naive_var - 2.5), 1.0)

        welford_stats = self.guard.reduce_telemetry_welford(samples)
        self.assertEqual(welford_stats.count, 5)
        self.assertAlmostEqual(welford_stats.sample_variance, 2.5, places=9)
        self.assertAlmostEqual(welford_stats.population_variance, 2.0, places=9)
        self.assertAlmostEqual(welford_stats.std_error, math.sqrt(2.5 / 5.0), places=9)

    def test_zero_exposure_safe_semantics_not_healthy_zero(self) -> None:
        """Zero delivered exposure yields None rates and INSUFFICIENT_EXPOSURE, never HEALTHY 0.0."""
        frames = [
            ComplaintStreamFrame("arm_cold", 1000, delivered_count=0, dismiss_count=0, unsubscribe_count=0, report_count=0),
            ComplaintStreamFrame("arm_cold", 1300, delivered_count=0, dismiss_count=0, unsubscribe_count=0, report_count=0),
        ]
        report = self.guard.evaluate_channel_stream("flash_ch", 1, "h" * 64, frames)
        self.assertEqual(report.overall_status, GuardrailStatus.INSUFFICIENT_EXPOSURE)
        self.assertFalse(report.should_trip_kill_switch)
        arm = report.arms[0]
        self.assertEqual(arm.status, GuardrailStatus.INSUFFICIENT_EXPOSURE)
        self.assertIsNone(arm.dismiss_rate)
        self.assertIsNone(arm.unsubscribe_rate)
        self.assertIsNone(arm.report_rate)
        self.assertIsNone(arm.composite_rate)
        self.assertIn("zero_exposure_denominator", arm.breach_reasons)

    def test_dirty_telemetry_frames_quarantined_without_crash(self) -> None:
        """Negative exposures, complaints > delivered, and NaN annoyance scores are quarantined cleanly."""
        frames = [
            ComplaintStreamFrame("arm_dirty", 1000, delivered_count=-5, dismiss_count=1, unsubscribe_count=0, report_count=0),
            ComplaintStreamFrame("arm_dirty", 1300, delivered_count=0, dismiss_count=4, unsubscribe_count=1, report_count=0),
            ComplaintStreamFrame("arm_dirty", 1600, delivered_count=10, dismiss_count=15, unsubscribe_count=0, report_count=0),
            ComplaintStreamFrame(
                "arm_dirty", 1900, delivered_count=100, dismiss_count=1, unsubscribe_count=0, report_count=0,
                annoyance_score=float("nan"),
            ),
        ]
        report = self.guard.evaluate_channel_stream("flash_ch", 1, "h" * 64, frames)
        self.assertEqual(report.overall_status, GuardrailStatus.ANOMALOUS_DENOMINATOR)
        self.assertEqual(report.total_quarantined_frames, 4)
        self.assertFalse(report.should_trip_kill_switch)
        self.assertIsNone(report.arms[0].report_rate)

    def test_critical_report_spike_triggers_kill_switch_recommendation(self) -> None:
        """Report rate exceeding critical threshold marks CRITICAL_BREACH and requests kill switch."""
        frames = [
            ComplaintStreamFrame("ctrl", 1000, delivered_count=2000, dismiss_count=100, unsubscribe_count=8, report_count=2),
            ComplaintStreamFrame("bad_push", 1000, delivered_count=2000, dismiss_count=450, unsubscribe_count=55, report_count=34),
        ]
        report = self.guard.evaluate_channel_stream(
            "flash_ch", 2, "a" * 64, frames, baseline_campaign_id="ctrl"
        )
        self.assertEqual(report.overall_status, GuardrailStatus.CRITICAL_BREACH)
        self.assertTrue(report.should_trip_kill_switch)
        self.assertEqual(report.severity, "CRITICAL")
        self.assertEqual(report.tripped_campaigns, ("bad_push",))

    def test_healthy_arms_pass_guardrail_cleanly(self) -> None:
        """Well-behaved push arms above min_exposure evaluate as HEALTHY with valid Wilson upper bounds."""
        frames = [
            ComplaintStreamFrame("ctrl", 1000, delivered_count=3000, dismiss_count=180, unsubscribe_count=10, report_count=3),
            ComplaintStreamFrame("treat", 1000, delivered_count=3000, dismiss_count=170, unsubscribe_count=9, report_count=2),
        ]
        report = self.guard.evaluate_channel_stream(
            "flash_ch", 1, "b" * 64, frames, baseline_campaign_id="ctrl"
        )
        self.assertEqual(report.overall_status, GuardrailStatus.HEALTHY)
        self.assertFalse(report.should_trip_kill_switch)
        for arm in report.arms:
            self.assertEqual(arm.status, GuardrailStatus.HEALTHY)
            self.assertIsNotNone(arm.wilson_upper_report)
            self.assertGreater(arm.wilson_upper_report, arm.report_rate)

    def test_below_min_exposure_does_not_false_trip(self) -> None:
        """Small sample with high raw ratio below min_exposure stays INSUFFICIENT_EXPOSURE."""
        frames = [
            ComplaintStreamFrame("tiny_arm", 1000, delivered_count=25, dismiss_count=10, unsubscribe_count=2, report_count=1),
        ]
        report = self.guard.evaluate_channel_stream("flash_ch", 1, "c" * 64, frames)
        self.assertEqual(report.overall_status, GuardrailStatus.INSUFFICIENT_EXPOSURE)
        self.assertFalse(report.should_trip_kill_switch)
        self.assertIsNotNone(report.arms[0].report_rate)

    def test_z_score_is_same_caliber_two_sample_rate_not_annoyance_se(self) -> None:
        """Breach z-score must use pooled frame-level *complaint-rate* variance, not annoyance SE.

        The annoyance SE is inflated here; a naive rate/annoyance-SE ratio would be ~3x too
        small. The correct same-caliber z must reconcile exactly to the Welch two-sample
        formula over the frame composite rates.
        """
        frames = [
            ComplaintStreamFrame("ctrl", 1000, delivered_count=2000, dismiss_count=100, unsubscribe_count=8, report_count=2, annoyance_score=0.014),
            ComplaintStreamFrame("ctrl", 1300, delivered_count=2100, dismiss_count=110, unsubscribe_count=9, report_count=3, annoyance_score=0.015),
            ComplaintStreamFrame("bad", 1000, delivered_count=2000, dismiss_count=300, unsubscribe_count=30, report_count=18, annoyance_score=0.09),
            ComplaintStreamFrame("bad", 1300, delivered_count=2100, dismiss_count=320, unsubscribe_count=32, report_count=20, annoyance_score=0.11),
        ]
        report = self.guard.evaluate_channel_stream(
            "flash_ch", 1, "d" * 64, frames, baseline_campaign_id="ctrl"
        )
        bad = next(arm for arm in report.arms if arm.campaign_id == "bad")
        ctrl = next(arm for arm in report.arms if arm.campaign_id == "ctrl")

        # Annoyance SE (per-frame score mean) is deliberate mismatched caliber and must NOT be used.
        self.assertGreater(bad.annoyance_stats.std_error, 0.0)
        naive_ratio = (bad.composite_rate - ctrl.composite_rate) / bad.annoyance_stats.std_error
        # The mismatched ratio is dramatically off; using it would badly understate significance.
        self.assertGreater(bad.z_score_vs_baseline / naive_ratio, 2.0)

        # Recompute the exact Welch two-sample z over frame composite rates.
        def frame_rates(arm_frames):
            return [
                (
                    self.thresholds.dismiss_weight * f.dismiss_count
                    + self.thresholds.unsubscribe_weight * f.unsubscribe_count
                    + self.thresholds.report_weight * f.report_count
                )
                / float(f.delivered_count)
                for f in arm_frames
            ]

        def mean_var(values):
            m = sum(values) / len(values)
            v = sum((x - m) ** 2 for x in values) / (len(values) - 1)
            return m, v

        bad_m, bad_v = mean_var(frame_rates([f for f in frames if f.campaign_id == "bad"]))
        ctrl_m, ctrl_v = mean_var(frame_rates([f for f in frames if f.campaign_id == "ctrl"]))
        se = math.sqrt(bad_v / 2 + ctrl_v / 2)
        expected_z = (bad_m - ctrl_m) / se
        self.assertAlmostEqual(bad.z_score_vs_baseline, expected_z, places=9)
        self.assertAlmostEqual(bad.rate_standard_error, se, places=9)

    def test_out_of_edition_out_of_window_and_late_frames_cannot_trip(self) -> None:
        """Rogue telemetry (wrong edition/hash, unknown campaign, out-of-window, late) never trips."""
        base = dict(delivered_count=2000, dismiss_count=520, unsubscribe_count=60, report_count=40)
        frames = [
            # Belongs to a *different* campaign version.
            ComplaintStreamFrame("bad", 1100, edition=2, config_hash="x" * 64, **base),
            # Not part of the current active edition at all.
            ComplaintStreamFrame("rogue_campaign", 1100, **base),
            # Falls outside the activity window.
            ComplaintStreamFrame("bad", 900, **base),
            ComplaintStreamFrame("bad", 5100, **base),
            # Arrived too late to act on.
            ComplaintStreamFrame("bad", 1100, observed_at_ts=1100 + 5000, **base),
        ]
        report = self.guard.evaluate_channel_stream(
            "flash_ch", 1, "a" * 64, frames,
            expected_delivery_shares={"bad": 1.0},
            known_campaign_ids={"bad"},
            activity_start_ts=1000,
            activity_end_ts=5000,
            now_ts=1100,
        )
        self.assertEqual(report.total_quarantined_frames, 5)
        self.assertFalse(report.should_trip_kill_switch)
        # Frames for the active "bad" campaign were stripped before exposure was counted.
        self.assertEqual(report.arms, ())
        self.assertIn("frame_edition_mismatch", report.quarantine_annotations)
        self.assertIn("campaign_not_in_active_edition", report.quarantine_annotations)
        self.assertIn("late_arriving_frame", report.quarantine_annotations)

    def test_late_but_clean_frame_within_grace_still_counts(self) -> None:
        """A frame within the lateness grace and inside the window still contributes."""
        frames = [
            ComplaintStreamFrame("bad", 1100, observed_at_ts=1100 + 300, **dict(
                delivered_count=2000, dismiss_count=520, unsubscribe_count=60, report_count=40
            )),
        ]
        report = self.guard.evaluate_channel_stream(
            "flash_ch", 1, "a" * 64, frames, now_ts=1100,
            expected_delivery_shares={"bad": 1.0}, known_campaign_ids={"bad"},
            activity_start_ts=1000, activity_end_ts=5000,
        )
        self.assertEqual(report.total_quarantined_frames, 0)
        self.assertTrue(report.should_trip_kill_switch)
        self.assertEqual(report.overall_status, GuardrailStatus.CRITICAL_BREACH)

    def test_traffic_skew_suspends_and_annotates_kill_switch(self) -> None:
        """When delivered reach is SRM-skewed, guardrail annotates and must not auto-trip."""
        frames = [
            # Baseline expected 20% of reach but delivered far more; bad arm expected 80%.
            ComplaintStreamFrame("ctrl", 1000, delivered_count=8000, dismiss_count=100, unsubscribe_count=8, report_count=2),
            ComplaintStreamFrame("bad", 1000, delivered_count=500, dismiss_count=260, unsubscribe_count=30, report_count=20),
        ]
        report = self.guard.evaluate_channel_stream(
            "flash_ch", 1, "a" * 64, frames,
            baseline_campaign_id="ctrl",
            expected_delivery_shares={"ctrl": 0.2, "bad": 0.8},
        )
        self.assertTrue(report.traffic_skew_suspected)
        self.assertTrue(report.kill_switch_suspended)
        self.assertFalse(report.should_trip_kill_switch)
        self.assertEqual(report.overall_status, GuardrailStatus.TRAFFIC_SKEW_SUSPENDED)
        self.assertTrue(any("reach_skew" in note for note in report.traffic_skew_annotations))
        self.assertTrue(any("traffic_skew_suspended" in note for note in report.traffic_skew_annotations))

    def test_balanced_reach_does_not_suspend(self) -> None:
        """Balanced delivery reach keeps the breaker armed for a genuine critical breach."""
        frames = [
            ComplaintStreamFrame("ctrl", 1000, delivered_count=2000, dismiss_count=100, unsubscribe_count=8, report_count=2),
            ComplaintStreamFrame("bad", 1000, delivered_count=2000, dismiss_count=520, unsubscribe_count=60, report_count=40),
        ]
        report = self.guard.evaluate_channel_stream(
            "flash_ch", 2, "a" * 64, frames,
            baseline_campaign_id="ctrl",
            expected_delivery_shares={"ctrl": 0.5, "bad": 0.5},
        )
        self.assertFalse(report.traffic_skew_suspected)
        self.assertFalse(report.kill_switch_suspended)
        self.assertTrue(report.should_trip_kill_switch)


if __name__ == "__main__":
    unittest.main()
