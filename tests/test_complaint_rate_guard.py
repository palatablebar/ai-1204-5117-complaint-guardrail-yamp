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


if __name__ == "__main__":
    unittest.main()
