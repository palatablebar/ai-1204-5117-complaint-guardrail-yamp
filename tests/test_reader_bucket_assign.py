"""Unit tests for M1 reader_bucket_assign."""

from __future__ import annotations

import math
import unittest

from news_ab_sentinel.reader_bucket_assign import (
    QuotaRequest,
    ReaderBucketAssignService,
)


class TestReaderBucketAssign(unittest.TestCase):
    """Verify deterministic reader routing, Hamilton slot conservation, and stable log-probs."""

    def setUp(self) -> None:
        self.svc = ReaderBucketAssignService(default_total_slots=10000, default_salt="unit-salt-m1")

    def test_largest_remainder_exact_slot_conservation(self) -> None:
        """Largest-remainder method conserves exact slot totals where naive rounding drifts."""
        weights = {"arm_a": 1.0, "arm_b": 1.0, "arm_c": 1.0}
        # Anti-naive counterexample: naive floor loses 1 slot (9999), naive round on 10001 drifts too
        naive_floor_sum = sum(int(math.floor((w / 3.0) * 10000)) for w in weights.values())
        self.assertNotEqual(naive_floor_sum, 10000)

        alloc = self.svc.apportion_from_mapping(weights, total_slots=10000)
        self.assertEqual(alloc.conservation_delta, 0)
        self.assertEqual(sum(alloc.allocated_slots.values()), 10000)
        self.assertEqual(sorted(alloc.allocated_slots.values()), [3333, 3333, 3334])
        # Deterministic tie-breaking assigns residual slot to lexicographically smallest arm_a
        self.assertEqual(alloc.allocated_slots["arm_a"], 3334)

        # Odd prime total_slots with fractional weights
        odd_weights = {"alpha": 0.125, "beta": 0.375, "gamma": 0.25, "delta": 0.25}
        odd_alloc = self.svc.apportion_from_mapping(odd_weights, total_slots=997)
        self.assertEqual(sum(odd_alloc.allocated_slots.values()), 997)
        self.assertEqual(odd_alloc.conservation_delta, 0)

    def test_log_sum_exp_extreme_logits_stable(self) -> None:
        """Log-sum-exp normalization handles extreme positive and negative logits without overflow."""
        high_logits = {"ctrl": 1200.0, "var_a": 1200.6931471805599, "var_b": 1200.0}
        with self.assertRaises(OverflowError):
            _ = math.exp(1200.0)

        high_res = self.svc.convert_logits_to_weights(high_logits)
        self.assertTrue(math.isfinite(high_res.log_normalizer))
        self.assertAlmostEqual(sum(high_res.probabilities.values()), 1.0, places=12)
        self.assertAlmostEqual(high_res.probabilities["var_a"], 0.5, places=6)
        self.assertAlmostEqual(high_res.probabilities["ctrl"], 0.25, places=6)

        low_logits = {"ctrl": -1200.0, "var_a": -1200.0, "var_b": -1201.3862943611198}
        low_res = self.svc.convert_logits_to_weights(low_logits)
        self.assertTrue(all(math.isfinite(v) for v in low_res.log_probabilities.values()))
        self.assertAlmostEqual(sum(low_res.probabilities.values()), 1.0, places=12)
        self.assertAlmostEqual(low_res.probabilities["ctrl"], 4.0 / 9.0, places=6)

    def test_apportion_from_logit_requests_preserves_conservation(self) -> None:
        """QuotaRequest with extreme logits yields exact conserved contiguous slot ranges."""
        reqs = [
            QuotaRequest(arm_id="exp_ctrl", weight=0.0, logit_score=950.0),
            QuotaRequest(arm_id="exp_fast", weight=0.0, logit_score=950.5),
            QuotaRequest(arm_id="exp_rank", weight=0.0, logit_score=949.8),
        ]
        alloc = self.svc.apportion_slots(reqs, total_slots=1000, start_offset=100)
        self.assertEqual(sum(alloc.allocated_slots.values()), 1000)
        self.assertEqual(alloc.ranges[0].slot_start, 100)
        self.assertEqual(alloc.ranges[-1].slot_end, 1100)
        for prev, curr in zip(alloc.ranges, alloc.ranges[1:]):
            self.assertEqual(prev.slot_end, curr.slot_start)

    def test_deterministic_reader_routing_and_salt_isolation(self) -> None:
        """Same reader+channel+salt always maps to identical slot; changing salt re-randomizes."""
        alloc = self.svc.apportion_from_mapping({"arm_a": 0.5, "arm_b": 0.5}, total_slots=10000)
        d1 = self.svc.route_reader("reader_88412", "flash_tech", alloc.ranges)
        d2 = self.svc.route_reader("reader_88412", "flash_tech", alloc.ranges)
        self.assertEqual(d1, d2)
        self.assertIn(d1.assigned_arm_id, {"arm_a", "arm_b"})

        different_slots = 0
        for idx in range(50):
            r_id = f"reader_{idx}"
            s_a = self.svc.route_reader(r_id, "flash_tech", alloc.ranges, layer_salt="salt_alpha").bucket_slot
            s_b = self.svc.route_reader(r_id, "flash_tech", alloc.ranges, layer_salt="salt_beta").bucket_slot
            if s_a != s_b:
                different_slots += 1
        self.assertGreater(different_slots, 45)

    def test_batch_routing_has_no_srm_for_uniform_readers(self) -> None:
        """SHA-256 salted hashing distributes 2,000 readers without triggering SRM."""
        alloc = self.svc.apportion_from_mapping({"ctrl": 0.5, "treat": 0.5}, total_slots=10000)
        readers = [f"user_news_{i:05d}" for i in range(2000)]
        summary = self.svc.route_batch(readers, "flash_finance", alloc.ranges)
        self.assertEqual(summary.total_readers, 2000)
        self.assertEqual(sum(summary.arm_counts.values()), 2000)
        self.assertFalse(summary.srm_suspected)
        self.assertLess(abs(summary.arm_counts["ctrl"] - 1000), 100)

    def test_rejects_invalid_weights_and_duplicate_arms(self) -> None:
        """Negative, NaN, zero-sum weights and duplicate arm IDs fail cleanly."""
        with self.assertRaises(ValueError):
            self.svc.apportion_from_mapping({"a": -0.1, "b": 1.0}, total_slots=100)
        with self.assertRaises(ValueError):
            self.svc.apportion_from_mapping({"a": float("nan"), "b": 1.0}, total_slots=100)
        with self.assertRaises(ValueError):
            self.svc.apportion_from_mapping({"a": 0.0, "b": 0.0}, total_slots=100)
        with self.assertRaises(ValueError):
            self.svc.apportion_slots(
                [QuotaRequest("dup", 0.5), QuotaRequest("dup", 0.5)],
                total_slots=100,
            )


if __name__ == "__main__":
    unittest.main()
