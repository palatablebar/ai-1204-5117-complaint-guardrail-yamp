"""Interval overlap solver and zero-overlap verification engine for mutex traffic slots."""

from __future__ import annotations

from typing import Sequence

from news_ab_sentinel.reader_bucket_assign.service import ReaderBucketAssignService

from .contracts import (
    CampaignSlotProposal,
    MutexConflictError,
    MutexSlotBand,
    SlotOverlapConflict,
)


def half_open_overlap(start_a: int, end_a: int, start_b: int, end_b: int) -> tuple[int, int] | None:
    """Return intersection (lo, hi) of two half-open intervals [a, b), or None if disjoint."""
    lo = max(start_a, start_b)
    hi = min(end_a, end_b)
    if lo < hi:
        return lo, hi
    return None


def validate_band_bounds(band: MutexSlotBand, total_slots: int) -> None:
    """Validate single band slot bounds and strict positive time window."""
    if not band.campaign_id or not band.campaign_id.strip():
        raise ValueError("campaign_id must be non-empty")
    if not band.strategy_name or not band.strategy_name.strip():
        raise ValueError(f"strategy_name must be non-empty for campaign '{band.campaign_id}'")
    if band.start_ts >= band.end_ts:
        raise ValueError(
            f"Campaign '{band.campaign_id}' has invalid time window "
            f"[{band.start_ts}, {band.end_ts}): start_ts must be < end_ts"
        )
    if band.slot_start < 0 or band.slot_end > total_slots or band.slot_start >= band.slot_end:
        raise ValueError(
            f"Campaign '{band.campaign_id}' has out-of-range slots "
            f"[{band.slot_start}, {band.slot_end}) for total_slots={total_slots}"
        )


def detect_mutex_conflicts(
    bands: Sequence[MutexSlotBand],
    total_slots: int,
) -> tuple[SlotOverlapConflict, ...]:
    """Check every pair of slot bands for simultaneous time-window and slot-range overlap."""
    for band in bands:
        validate_band_bounds(band, total_slots)

    conflicts: list[SlotOverlapConflict] = []
    ordered = sorted(bands, key=lambda b: (b.start_ts, b.slot_start, b.campaign_id))
    count = len(ordered)
    for idx in range(count):
        left = ordered[idx]
        for jdx in range(idx + 1, count):
            right = ordered[jdx]
            win_ov = half_open_overlap(left.start_ts, left.end_ts, right.start_ts, right.end_ts)
            if win_ov is None:
                continue
            if left.campaign_id == right.campaign_id:
                conflicts.append(
                    SlotOverlapConflict(
                        campaign_a=left.campaign_id,
                        campaign_b=right.campaign_id,
                        overlap_slot_start=min(left.slot_start, right.slot_start),
                        overlap_slot_end=max(left.slot_end, right.slot_end),
                        overlap_window_start=win_ov[0],
                        overlap_window_end=win_ov[1],
                        reason="duplicate_campaign_in_overlapping_window",
                    )
                )
                continue
            slot_ov = half_open_overlap(left.slot_start, left.slot_end, right.slot_start, right.slot_end)
            if slot_ov is not None:
                conflicts.append(
                    SlotOverlapConflict(
                        campaign_a=left.campaign_id,
                        campaign_b=right.campaign_id,
                        overlap_slot_start=slot_ov[0],
                        overlap_slot_end=slot_ov[1],
                        overlap_window_start=win_ov[0],
                        overlap_window_end=win_ov[1],
                        reason="mutex_slot_and_window_collision",
                    )
                )
    return tuple(conflicts)


def verify_zero_overlap_sweepline(bands: Sequence[MutexSlotBand], total_slots: int) -> dict[str, int]:
    """Run a sweep-line across all window transition timestamps to verify max slot occupancy <= 1."""
    conflicts = detect_mutex_conflicts(bands, total_slots)
    if conflicts:
        detail = "; ".join(
            f"{c.campaign_a}<->{c.campaign_b} slots[{c.overlap_slot_start},{c.overlap_slot_end}) "
            f"ts[{c.overlap_window_start},{c.overlap_window_end})"
            for c in conflicts[:4]
        )
        raise MutexConflictError(
            f"Detected {len(conflicts)} mutex slot/window conflict(s): {detail}",
            conflicts=conflicts,
        )

    event_timestamps = sorted({b.start_ts for b in bands})
    peak_allocated = 0
    max_concurrent_campaigns = 0
    for ts in event_timestamps:
        active = [b for b in bands if b.active_at(ts)]
        max_concurrent_campaigns = max(max_concurrent_campaigns, len(active))
        active_slots = sum(b.slot_count for b in active)
        if active_slots > total_slots:
            raise MutexConflictError(
                f"Active slot sum {active_slots} exceeds total_slots {total_slots} at ts={ts}"
            )
        peak_allocated = max(peak_allocated, active_slots)
    return {
        "peak_allocated_slots": peak_allocated,
        "max_concurrent_campaigns": max_concurrent_campaigns,
        "checked_timestamps": len(event_timestamps),
    }


def materialize_proposals_to_bands(
    proposals: Sequence[CampaignSlotProposal],
    total_slots: int,
    bucket_service: ReaderBucketAssignService,
) -> tuple[MutexSlotBand, ...]:
    """Convert fixed and weight-based campaign proposals into verified zero-overlap MutexSlotBands."""
    if total_slots <= 0:
        raise ValueError("total_slots must be positive")
    if not proposals:
        return ()

    fixed_bands: list[MutexSlotBand] = []
    auto_proposals: list[CampaignSlotProposal] = []
    for prop in proposals:
        if prop.start_ts >= prop.end_ts:
            raise ValueError(
                f"Proposal '{prop.campaign_id}' has invalid window [{prop.start_ts}, {prop.end_ts})"
            )
        has_start = prop.fixed_slot_start is not None
        has_end = prop.fixed_slot_end is not None
        if has_start != has_end:
            raise ValueError(
                f"Proposal '{prop.campaign_id}' must specify both fixed_slot_start and fixed_slot_end"
            )
        if has_start and has_end:
            fixed_bands.append(
                MutexSlotBand(
                    campaign_id=prop.campaign_id,
                    strategy_name=prop.strategy_name,
                    slot_start=int(prop.fixed_slot_start),  # type: ignore[arg-type]
                    slot_end=int(prop.fixed_slot_end),  # type: ignore[arg-type]
                    start_ts=prop.start_ts,
                    end_ts=prop.end_ts,
                    is_holdback=prop.is_holdback,
                )
            )
        else:
            auto_proposals.append(prop)

    # First verify fixed bands have no internal collisions
    if fixed_bands:
        verify_zero_overlap_sweepline(fixed_bands, total_slots)

    generated_bands: list[MutexSlotBand] = list(fixed_bands)
    if auto_proposals:
        # Compute free contiguous gaps not occupied by fixed bands that overlap auto windows
        auto_min_ts = min(p.start_ts for p in auto_proposals)
        auto_max_ts = max(p.end_ts for p in auto_proposals)
        blocking_ranges = sorted(
            (b.slot_start, b.slot_end)
            for b in fixed_bands
            if half_open_overlap(b.start_ts, b.end_ts, auto_min_ts, auto_max_ts) is not None
        )
        free_gaps: list[tuple[int, int]] = []
        cursor = 0
        for b_start, b_end in blocking_ranges:
            if cursor < b_start:
                free_gaps.append((cursor, b_start))
            cursor = max(cursor, b_end)
        if cursor < total_slots:
            free_gaps.append((cursor, total_slots))

        free_total = sum(end - start for start, end in free_gaps)
        if free_total <= 0:
            raise MutexConflictError(
                "No remaining free mutex slots available for weight-based proposals"
            )

        weight_map = {p.campaign_id: p.weight for p in auto_proposals}
        if len(weight_map) != len(auto_proposals):
            raise ValueError("Duplicate campaign_id in auto-allocated proposals")

        quota_alloc = bucket_service.apportion_from_mapping(
            weights_by_arm=weight_map,
            total_slots=free_total,
            start_offset=0,
        )
        prop_by_id = {p.campaign_id: p for p in auto_proposals}
        gap_index = 0
        gap_cursor = free_gaps[0][0]
        for cid in sorted(quota_alloc.allocated_slots.keys()):
            needed = quota_alloc.allocated_slots[cid]
            if needed <= 0:
                continue
            prop = prop_by_id[cid]
            placed = False
            while gap_index < len(free_gaps):
                gap_end = free_gaps[gap_index][1]
                if gap_end - gap_cursor >= needed:
                    generated_bands.append(
                        MutexSlotBand(
                            campaign_id=prop.campaign_id,
                            strategy_name=prop.strategy_name,
                            slot_start=gap_cursor,
                            slot_end=gap_cursor + needed,
                            start_ts=prop.start_ts,
                            end_ts=prop.end_ts,
                            is_holdback=prop.is_holdback,
                        )
                    )
                    gap_cursor += needed
                    placed = True
                    break
                gap_index += 1
                if gap_index < len(free_gaps):
                    gap_cursor = free_gaps[gap_index][0]
            if not placed:
                raise MutexConflictError(
                    f"Unable to place contiguous slot block of size {needed} for campaign '{cid}'"
                )

    ordered_result = tuple(sorted(generated_bands, key=lambda b: (b.slot_start, b.start_ts, b.campaign_id)))
    verify_zero_overlap_sweepline(ordered_result, total_slots)
    return ordered_result
