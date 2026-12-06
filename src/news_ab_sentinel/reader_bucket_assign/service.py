"""Service facade for M1 reader bucket assignment and slot quota apportionment."""

from __future__ import annotations

from typing import Mapping, Sequence

from .contracts import (
    BucketDistributionSummary,
    LogitWeightResult,
    QuotaRequest,
    ReaderRoutingDecision,
    SlotQuotaAllocation,
    SlotRangeSpec,
)
from .hash_router import (
    allocate_slots_largest_remainder,
    chi_square_srm_statistic,
    compute_reader_slot,
    normalize_logits_stable,
)


class ReaderBucketAssignService:
    """Deterministic traffic apportionment and reader bucketing service."""

    def __init__(self, default_total_slots: int = 10000, default_salt: str = "news-flash-layer-salt-2026") -> None:
        if default_total_slots <= 0:
            raise ValueError("default_total_slots must be positive")
        self.default_total_slots = default_total_slots
        self.default_salt = default_salt

    def convert_logits_to_weights(self, logits_by_arm: Mapping[str, float]) -> LogitWeightResult:
        """Transform raw arm priority logits into stabilized probabilities and log-probabilities."""
        return normalize_logits_stable(logits_by_arm)

    def apportion_slots(
        self,
        requests: Sequence[QuotaRequest],
        total_slots: int | None = None,
        start_offset: int = 0,
    ) -> SlotQuotaAllocation:
        """Apportion integer slots across QuotaRequests using weights or stabilized logits."""
        if not requests:
            raise ValueError("requests must not be empty")
        slots = self.default_total_slots if total_slots is None else total_slots
        seen: set[str] = set()
        for req in requests:
            if req.arm_id in seen:
                raise ValueError(f"Duplicate arm_id in quota requests: '{req.arm_id}'")
            seen.add(req.arm_id)

        use_logits = all(req.logit_score is not None for req in requests)
        if use_logits:
            logit_map = {req.arm_id: float(req.logit_score or 0.0) for req in requests}
            weights = normalize_logits_stable(logit_map).probabilities
        else:
            weights = {req.arm_id: req.weight for req in requests}

        return allocate_slots_largest_remainder(
            total_slots=slots,
            weights_by_arm=weights,
            start_offset=start_offset,
        )

    def apportion_from_mapping(
        self,
        weights_by_arm: Mapping[str, float],
        total_slots: int | None = None,
        start_offset: int = 0,
    ) -> SlotQuotaAllocation:
        """Apportion integer slots directly from an arm_id -> weight mapping."""
        slots = self.default_total_slots if total_slots is None else total_slots
        return allocate_slots_largest_remainder(
            total_slots=slots,
            weights_by_arm=weights_by_arm,
            start_offset=start_offset,
        )

    def route_reader(
        self,
        reader_id: str,
        channel_id: str,
        ranges: Sequence[SlotRangeSpec],
        total_slots: int | None = None,
        layer_salt: str | None = None,
        fallback_arm_id: str = "unallocated_fallback",
    ) -> ReaderRoutingDecision:
        """Deterministically route a reader to the unique slot range containing their hash bucket."""
        slots = self.default_total_slots if total_slots is None else total_slots
        salt = self.default_salt if layer_salt is None else layer_salt
        bucket = compute_reader_slot(
            reader_id=reader_id,
            channel_id=channel_id,
            layer_salt=salt,
            total_slots=slots,
        )
        matched_arm = fallback_arm_id
        for spec in ranges:
            if spec.contains(bucket):
                matched_arm = spec.arm_id
                break
        return ReaderRoutingDecision(
            reader_id=reader_id,
            channel_id=channel_id,
            bucket_slot=bucket,
            assigned_arm_id=matched_arm,
            total_slots=slots,
            layer_salt=salt,
        )

    def route_batch(
        self,
        reader_ids: Sequence[str],
        channel_id: str,
        ranges: Sequence[SlotRangeSpec],
        total_slots: int | None = None,
        layer_salt: str | None = None,
        fallback_arm_id: str = "unallocated_fallback",
    ) -> BucketDistributionSummary:
        """Route a batch of readers and compute empirical distribution plus SRM chi-square."""
        slots = self.default_total_slots if total_slots is None else total_slots
        salt = self.default_salt if layer_salt is None else layer_salt
        counts: dict[str, int] = {spec.arm_id: 0 for spec in ranges}
        decisions: list[ReaderRoutingDecision] = []
        for reader_id in reader_ids:
            decision = self.route_reader(
                reader_id=reader_id,
                channel_id=channel_id,
                ranges=ranges,
                total_slots=slots,
                layer_salt=salt,
                fallback_arm_id=fallback_arm_id,
            )
            decisions.append(decision)
            counts[decision.assigned_arm_id] = counts.get(decision.assigned_arm_id, 0) + 1

        expected_shares = {
            spec.arm_id: spec.slot_count / float(slots)
            for spec in ranges
            if spec.slot_count > 0
        }
        chi_sq, srm_flag = chi_square_srm_statistic(counts, expected_shares)
        return BucketDistributionSummary(
            channel_id=channel_id,
            total_readers=len(reader_ids),
            arm_counts=counts,
            expected_shares=expected_shares,
            chi_square_stat=chi_sq,
            srm_suspected=srm_flag,
            decisions=tuple(decisions),
        )
