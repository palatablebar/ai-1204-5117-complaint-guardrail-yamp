"""Deterministic hashing, Hamilton largest-remainder slot allocator, and log-sum-exp engine."""

from __future__ import annotations

import hashlib
import math
from typing import Mapping, Sequence

from .contracts import LogitWeightResult, SlotQuotaAllocation, SlotRangeSpec


def _validate_finite_number(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a numeric value, got {type(value).__name__}")
    val = float(value)
    if not math.isfinite(val):
        raise ValueError(f"{name} must be finite, got {value}")
    return val


def compute_reader_slot(
    reader_id: str,
    channel_id: str,
    layer_salt: str,
    total_slots: int = 10000,
) -> int:
    """Map a reader deterministically into [0, total_slots) via salted SHA-256."""
    if not reader_id or not reader_id.strip():
        raise ValueError("reader_id must be non-empty")
    if not channel_id or not channel_id.strip():
        raise ValueError("channel_id must be non-empty")
    if total_slots <= 0:
        raise ValueError("total_slots must be a positive integer")
    material = f"{layer_salt}|{channel_id}|{reader_id}".encode("utf-8")
    digest = hashlib.sha256(material).digest()
    bucket_int = int.from_bytes(digest[:8], byteorder="big", signed=False)
    return bucket_int % total_slots


def compute_log_sum_exp(values: Sequence[float]) -> float:
    """Evaluate log(sum(exp(x_i))) without overflow or underflow using max-shift stabilization."""
    if not values:
        raise ValueError("values must be non-empty for log_sum_exp")
    cleaned = [_validate_finite_number(f"logit[{idx}]", item) for idx, item in enumerate(values)]
    peak = max(cleaned)
    shifted_sum = sum(math.exp(item - peak) for item in cleaned)
    return peak + math.log(shifted_sum)


def normalize_logits_stable(logits_by_arm: Mapping[str, float]) -> LogitWeightResult:
    """Convert raw priority logits into exact finite log-probabilities and probabilities."""
    if not logits_by_arm:
        raise ValueError("logits_by_arm must not be empty")
    cleaned: dict[str, float] = {}
    for arm_id, raw_score in logits_by_arm.items():
        if not arm_id or not arm_id.strip():
            raise ValueError("arm_id must be non-empty")
        cleaned[arm_id] = _validate_finite_number(f"logit[{arm_id}]", raw_score)
    ordered_keys = sorted(cleaned.keys())
    ordered_vals = [cleaned[k] for k in ordered_keys]
    log_z = compute_log_sum_exp(ordered_vals)
    log_probs: dict[str, float] = {}
    probs: dict[str, float] = {}
    for key in ordered_keys:
        lp = cleaned[key] - log_z
        log_probs[key] = lp
        probs[key] = math.exp(lp)
    prob_sum = sum(probs.values())
    if prob_sum > 0.0 and not math.isclose(prob_sum, 1.0, rel_tol=1e-12, abs_tol=1e-12):
        for key in ordered_keys:
            probs[key] = probs[key] / prob_sum
    return LogitWeightResult(
        log_normalizer=log_z,
        probabilities=probs,
        log_probabilities=log_probs,
        max_logit=max(ordered_vals),
        min_logit=min(ordered_vals),
    )


def allocate_slots_largest_remainder(
    total_slots: int,
    weights_by_arm: Mapping[str, float],
    start_offset: int = 0,
) -> SlotQuotaAllocation:
    """Apportion integer slots via Hamilton largest-remainder method with exact slot conservation."""
    if not isinstance(total_slots, int) or isinstance(total_slots, bool) or total_slots <= 0:
        raise ValueError("total_slots must be a positive integer")
    if start_offset < 0:
        raise ValueError("start_offset must be non-negative")
    if not weights_by_arm:
        raise ValueError("weights_by_arm must not be empty")

    cleaned_weights: dict[str, float] = {}
    for arm_id, raw_weight in weights_by_arm.items():
        if not arm_id or not arm_id.strip():
            raise ValueError("arm_id must be non-empty")
        val = _validate_finite_number(f"weight[{arm_id}]", raw_weight)
        if val < 0.0:
            raise ValueError(f"weight for '{arm_id}' must be non-negative, got {val}")
        cleaned_weights[arm_id] = val

    total_weight = sum(cleaned_weights.values())
    if total_weight <= 0.0:
        raise ValueError("sum of weights must be strictly positive")

    exact_quotas: dict[str, float] = {}
    floors: dict[str, int] = {}
    remainders: dict[str, float] = {}
    for arm_id, weight in cleaned_weights.items():
        quota = (weight / total_weight) * total_slots
        floor_val = int(math.floor(quota))
        exact_quotas[arm_id] = quota
        floors[arm_id] = floor_val
        remainders[arm_id] = quota - floor_val

    residual = total_slots - sum(floors.values())
    ranked_arms = sorted(
        cleaned_weights.keys(),
        key=lambda arm: (-remainders[arm], -cleaned_weights[arm], arm),
    )
    allocated = dict(floors)
    for idx in range(residual):
        target_arm = ranked_arms[idx]
        allocated[target_arm] += 1

    ranges: list[SlotRangeSpec] = []
    cursor = start_offset
    for arm_id in sorted(allocated.keys()):
        count = allocated[arm_id]
        ranges.append(SlotRangeSpec(arm_id=arm_id, slot_start=cursor, slot_end=cursor + count))
        cursor += count

    conservation_delta = sum(allocated.values()) - total_slots
    if conservation_delta != 0:
        raise AssertionError(f"Slot conservation violated: delta={conservation_delta}")

    return SlotQuotaAllocation(
        total_slots=total_slots,
        allocated_slots=allocated,
        exact_quotas=exact_quotas,
        remainders=remainders,
        ranges=tuple(ranges),
        conservation_delta=conservation_delta,
    )


def chi_square_srm_statistic(
    observed_counts: Mapping[str, int],
    expected_shares: Mapping[str, float],
) -> tuple[float, bool]:
    """Compute Pearson chi-square statistic to detect sample ratio mismatch across arms."""
    total_obs = sum(observed_counts.values())
    if total_obs <= 0:
        return 0.0, False
    total_share = sum(v for v in expected_shares.values() if v > 0.0)
    if total_share <= 0.0:
        return 0.0, False

    chi_sq = 0.0
    active_arms = 0
    for arm_id, share in expected_shares.items():
        if share <= 0.0:
            continue
        expected = total_obs * (share / total_share)
        if expected <= 0.0:
            continue
        obs = observed_counts.get(arm_id, 0)
        chi_sq += ((obs - expected) ** 2) / expected
        active_arms += 1

    df = max(1, active_arms - 1)
    # Approximate 99.9% critical value using Wilson-Hilferty normal approximation for df >= 1
    z_crit = 3.0902
    crit = df * ((1.0 - 2.0 / (9.0 * df) + z_crit * math.sqrt(2.0 / (9.0 * df))) ** 3)
    return chi_sq, chi_sq > crit
