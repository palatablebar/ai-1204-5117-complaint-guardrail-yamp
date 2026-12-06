"""Unit tests for M5 cuped_lift_estimator."""

from __future__ import annotations

import unittest

from news_ab_sentinel.cuped_lift_estimator import (
    CovariateLeakageError,
    CupedLiftEstimatorService,
    CupedPolicyConfig,
    ReaderMetricObservation,
)


def _build_correlated_observations(
    n_per_arm: int,
    true_lift: float,
    exp_start_ts: int,
    leak_rows: int = 0,
) -> list[ReaderMetricObservation]:
    rows: list[ReaderMetricObservation] = []
    for idx in range(n_per_arm):
        x = 1.0 + (idx % 10) * 0.65
        noise = 0.04 if (idx % 2 == 0) else -0.04
        rows.append(
            ReaderMetricObservation(
                reader_id=f"ctrl_{idx}",
                arm_id="ctrl",
                is_treatment=False,
                pre_covariate_x=x,
                outcome_y=x + noise,
                covariate_window_end_ts=exp_start_ts - 60,
                outcome_window_start_ts=exp_start_ts + 60,
            )
        )
        rows.append(
            ReaderMetricObservation(
                reader_id=f"treat_{idx}",
                arm_id="treat",
                is_treatment=True,
                pre_covariate_x=x,
                outcome_y=x + true_lift - noise,
                covariate_window_end_ts=exp_start_ts - 60,
                outcome_window_start_ts=exp_start_ts + 60,
            )
        )
    # Inject future-period leaked covariates that absorb treatment effect into X
    for idx in range(leak_rows):
        rows.append(
            ReaderMetricObservation(
                reader_id=f"leaked_treat_{idx}",
                arm_id="treat",
                is_treatment=True,
                pre_covariate_x=20.0 + true_lift,
                outcome_y=20.0 + true_lift,
                covariate_window_end_ts=exp_start_ts + 900,
                outcome_window_start_ts=exp_start_ts + 60,
            )
        )
    return rows


class TestCupedLiftEstimator(unittest.TestCase):
    """Verify strict pre-period anti-leakage CUPED estimation and variance reduction."""

    def setUp(self) -> None:
        self.cfg = CupedPolicyConfig(confidence_z=1.96, min_arm_samples=10, reject_on_leakage=False)
        self.svc = CupedLiftEstimatorService(config=self.cfg)
        self.exp_start = 1765000000

    def test_strict_pre_period_covariate_blocks_future_leakage(self) -> None:
        """Covariates crossing experiment_start_ts are blocked so future leakage cannot bias lift."""
        # Classic CUPED leakage counterexample: in-experiment treatment boost leaks into covariate X,
        # causing unguarded CUPED to subtract the treatment effect and mask the true +0.50 lift.
        obs = _build_correlated_observations(n_per_arm=20, true_lift=0.5, exp_start_ts=self.exp_start)
        for idx in range(20):
            base_x = 1.0 + (idx % 10) * 0.65
            obs.append(
                ReaderMetricObservation(
                    reader_id=f"leak_bias_{idx}",
                    arm_id="treat",
                    is_treatment=True,
                    pre_covariate_x=base_x + 2.5,
                    outcome_y=base_x + 0.5,
                    covariate_window_end_ts=self.exp_start + 1800,
                    outcome_window_start_ts=self.exp_start + 120,
                )
            )
        diag = self.svc.diagnose_leakage_bias("flash_fin", 1, "h" * 64, self.exp_start, obs)
        strict = diag["strict_estimate"]
        unguarded = diag["unguarded_leaky_estimate"]

        self.assertEqual(strict["leakage_audit"]["leaked_rows_blocked"], 20)
        self.assertEqual(strict["status"], "COMPLETED_WITH_LEAKAGE_QUARANTINED")
        self.assertAlmostEqual(strict["cuped_lift"], 0.5, places=2)
        # Anti-naive counterexample: unguarded CUPED using future features severely distorts lift
        self.assertGreater(abs(unguarded["cuped_lift"] - 0.5), 0.3)

    def test_strict_reject_mode_raises_covariate_leakage_error(self) -> None:
        """When reject_on_leakage=True, any future covariate crossing raises CovariateLeakageError."""
        obs = _build_correlated_observations(n_per_arm=12, true_lift=0.4, exp_start_ts=self.exp_start, leak_rows=2)
        strict_cfg = CupedPolicyConfig(min_arm_samples=10, reject_on_leakage=True)
        with self.assertRaises(CovariateLeakageError) as ctx:
            self.svc.estimate_lift("flash_fin", 1, "h" * 64, self.exp_start, obs, config=strict_cfg)
        self.assertEqual(ctx.exception.leaked_count, 2)

    def test_cuped_achieves_substantial_variance_reduction(self) -> None:
        """Strong pre-period correlation yields >90% variance reduction and tighter CI."""
        obs = _build_correlated_observations(n_per_arm=30, true_lift=0.35, exp_start_ts=self.exp_start)
        res = self.svc.estimate_lift("flash_fin", 1, "h" * 64, self.exp_start, obs)
        self.assertEqual(res.status, "COMPLETED")
        self.assertAlmostEqual(res.cuped_lift, 0.35, places=3)
        self.assertGreater(res.variance_reduction_ratio, 0.90)
        self.assertLess(res.cuped_se, res.raw_se * 0.3)
        self.assertTrue(res.statistically_significant)
        self.assertGreater(res.ci_lower, 0.0)

    def test_zero_variance_covariate_falls_back_to_zero_theta(self) -> None:
        """Constant pre-period covariate safely sets theta=0 without division by zero."""
        obs: list[ReaderMetricObservation] = []
        for idx in range(15):
            obs.append(
                ReaderMetricObservation(
                    f"c_{idx}", "ctrl", False, 1.0, 2.0 + (idx % 3) * 0.1,
                    self.exp_start - 10, self.exp_start + 10,
                )
            )
            obs.append(
                ReaderMetricObservation(
                    f"t_{idx}", "treat", True, 1.0, 2.5 + (idx % 3) * 0.1,
                    self.exp_start - 10, self.exp_start + 10,
                )
            )
        res = self.svc.estimate_lift("flash_fin", 1, "h" * 64, self.exp_start, obs)
        self.assertEqual(res.cuped_theta, 0.0)
        self.assertAlmostEqual(res.cuped_lift, res.raw_lift, places=9)
        self.assertEqual(res.variance_reduction_ratio, 0.0)

    def test_nonfinite_rows_dropped_and_insufficient_samples_handled(self) -> None:
        """NaN/Inf metrics are dropped cleanly; too few valid rows yield INSUFFICIENT_SAMPLES."""
        obs = [
            ReaderMetricObservation("c1", "ctrl", False, float("nan"), 1.0, self.exp_start - 5, self.exp_start + 5),
            ReaderMetricObservation("t1", "treat", True, 1.0, float("inf"), self.exp_start - 5, self.exp_start + 5),
            ReaderMetricObservation("c2", "ctrl", False, 1.0, 1.2, self.exp_start - 5, self.exp_start + 5),
        ]
        res = self.svc.estimate_lift("flash_fin", 1, "h" * 64, self.exp_start, obs)
        self.assertEqual(res.status, "INSUFFICIENT_SAMPLES")
        self.assertEqual(res.leakage_audit.invalid_rows_dropped, 2)
        self.assertIsNone(res.cuped_lift)

    def test_covariate_crossing_outcome_start_blocked_even_before_exp_start(self) -> None:
        """Covariate closing after outcome_window_start_ts is also rejected as leakage."""
        obs = _build_correlated_observations(n_per_arm=12, true_lift=0.2, exp_start_ts=self.exp_start)
        obs.append(
            ReaderMetricObservation(
                reader_id="bad_order_1",
                arm_id="treat",
                is_treatment=True,
                pre_covariate_x=5.0,
                outcome_y=5.0,
                covariate_window_end_ts=self.exp_start - 10,
                outcome_window_start_ts=self.exp_start - 50,
            )
        )
        res = self.svc.estimate_lift("flash_fin", 1, "h" * 64, self.exp_start, obs)
        self.assertEqual(res.leakage_audit.leaked_rows_blocked, 1)
        self.assertIn("bad_order_1", res.leakage_audit.leaked_reader_ids)


if __name__ == "__main__":
    unittest.main()
