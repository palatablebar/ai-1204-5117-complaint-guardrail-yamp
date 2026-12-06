"""Independent zero-overlap, slot-conservation, and edition-chain reconciliation engine."""

from __future__ import annotations

import hashlib
from typing import Any, Sequence

from news_ab_sentinel.campaign_version_ctl.contracts import ChannelEditionRecord
from news_ab_sentinel.kill_switch_executor.contracts import KillSwitchTicket

from .contracts import (
    EditionChainCheck,
    SlotConservationCheck,
    ZeroOverlapAuditCheck,
)


def audit_zero_overlap_invariants(snapshot_payload: dict[str, Any]) -> ZeroOverlapAuditCheck:
    """Independently check slot disjointness across every active timestamp in a snapshot."""
    total_slots = int(snapshot_payload.get("total_slots", 0))
    bands = list(snapshot_payload.get("bands", []))
    violations: list[str] = []

    if total_slots <= 0:
        return ZeroOverlapAuditCheck(
            passed=False,
            checked_timestamps=0,
            max_slot_occupancy=0,
            violation_messages=("total_slots must be positive",),
        )

    timestamps: set[int] = set()
    for idx, band in enumerate(bands):
        cid = str(band.get("campaign_id", f"band_{idx}"))
        s_start = int(band["slot_start"])
        s_end = int(band["slot_end"])
        t_start = int(band["start_ts"])
        t_end = int(band["end_ts"])
        if t_start >= t_end:
            violations.append(f"{cid}: reversed time window [{t_start}, {t_end})")
        if s_start < 0 or s_end > total_slots or s_start >= s_end:
            violations.append(f"{cid}: slot range [{s_start}, {s_end}) outside [0, {total_slots})")
        timestamps.add(t_start)

    max_occupancy = 0
    sorted_ts = sorted(timestamps)
    for ts in sorted_ts:
        active = [
            b for b in bands if int(b["start_ts"]) <= ts < int(b["end_ts"])
        ]
        ordered = sorted(active, key=lambda b: (int(b["slot_start"]), int(b["slot_end"])))
        if ordered:
            max_occupancy = max(max_occupancy, 1)
        prev_end = -1
        prev_cid = ""
        for item in ordered:
            s_start = int(item["slot_start"])
            s_end = int(item["slot_end"])
            cid = str(item.get("campaign_id", "unknown"))
            if s_start < prev_end:
                max_occupancy = max(max_occupancy, 2)
                violations.append(
                    f"ts={ts}: overlap between '{prev_cid}' (end={prev_end}) and '{cid}' (start={s_start})"
                )
            if s_end > prev_end:
                prev_end = s_end
                prev_cid = cid

    return ZeroOverlapAuditCheck(
        passed=len(violations) == 0,
        checked_timestamps=len(sorted_ts),
        max_slot_occupancy=max_occupancy,
        violation_messages=tuple(violations),
    )


def audit_slot_conservation(
    snapshot_payload: dict[str, Any],
    require_full_allocation: bool = False,
) -> SlotConservationCheck:
    """Audit integer slot conservation across active slices of a channel snapshot."""
    total_slots = int(snapshot_payload.get("total_slots", 0))
    bands = list(snapshot_payload.get("bands", []))
    violations: list[str] = []

    if total_slots <= 0:
        return SlotConservationCheck(
            passed=False,
            total_slots=total_slots,
            peak_allocated_slots=0,
            min_allocated_slots=0,
            unallocated_at_peak=0,
            violation_messages=("total_slots must be positive",),
        )

    timestamps = sorted({int(b["start_ts"]) for b in bands})
    if not timestamps:
        if require_full_allocation:
            violations.append("no active bands present when full allocation required")
        return SlotConservationCheck(
            passed=len(violations) == 0,
            total_slots=total_slots,
            peak_allocated_slots=0,
            min_allocated_slots=0,
            unallocated_at_peak=total_slots,
            violation_messages=tuple(violations),
        )

    slice_totals: list[int] = []
    for ts in timestamps:
        active = [b for b in bands if int(b["start_ts"]) <= ts < int(b["end_ts"])]
        allocated = sum(int(b["slot_end"]) - int(b["slot_start"]) for b in active)
        slice_totals.append(allocated)
        if allocated > total_slots:
            violations.append(f"ts={ts}: allocated slots {allocated} exceed total_slots {total_slots}")
        if require_full_allocation and allocated != total_slots:
            violations.append(
                f"ts={ts}: expected full conservation {total_slots}, got {allocated}"
            )

    peak = max(slice_totals)
    low = min(slice_totals)
    return SlotConservationCheck(
        passed=len(violations) == 0,
        total_slots=total_slots,
        peak_allocated_slots=peak,
        min_allocated_slots=low,
        unallocated_at_peak=total_slots - peak,
        violation_messages=tuple(violations),
    )


def audit_edition_and_ticket_chain(
    history: Sequence[ChannelEditionRecord],
    tickets: Sequence[KillSwitchTicket],
) -> EditionChainCheck:
    """Verify monotonic WAL editions and exact edition/hash linkage for every kill-switch ticket."""
    violations: list[str] = []
    by_edition: dict[int, ChannelEditionRecord] = {}

    for idx, rec in enumerate(history, start=1):
        if rec.edition != idx:
            violations.append(f"non-monotonic edition at position {idx}: found {rec.edition}")
        if len(rec.config_hash) != 64:
            violations.append(f"edition {rec.edition} has invalid SHA-256 config_hash length")
        by_edition[rec.edition] = rec

    for ticket in tickets:
        src = by_edition.get(ticket.source_edition)
        dst = by_edition.get(ticket.rollback_edition)
        if src is None:
            violations.append(f"ticket {ticket.ticket_id} references missing source_edition {ticket.source_edition}")
            continue
        if dst is None:
            violations.append(
                f"ticket {ticket.ticket_id} references missing rollback_edition {ticket.rollback_edition}"
            )
            continue
        if ticket.rollback_edition != ticket.source_edition + 1:
            violations.append(
                f"ticket {ticket.ticket_id} edition jump {ticket.source_edition}->{ticket.rollback_edition} is not +1"
            )
        if src.config_hash != ticket.source_config_hash:
            violations.append(f"ticket {ticket.ticket_id} source_config_hash mismatch")
        if dst.config_hash != ticket.rollback_config_hash:
            violations.append(f"ticket {ticket.ticket_id} rollback_config_hash mismatch")
        if dst.status != "ROLLED_BACK":
            violations.append(
                f"ticket {ticket.ticket_id} target edition {dst.edition} status is '{dst.status}', expected ROLLED_BACK"
            )

    latest = history[-1].edition if history else 0
    return EditionChainCheck(
        passed=len(violations) == 0,
        edition_count=len(history),
        latest_edition=latest,
        ticket_count=len(tickets),
        violation_messages=tuple(violations),
    )


def build_audit_id(channel_id: str, edition: int, config_hash: str) -> str:
    """Generate deterministic audit receipt ID from channel, edition, and config digest."""
    raw = f"audit|{channel_id}|{edition}|{config_hash}".encode("utf-8")
    return "aud-" + hashlib.sha256(raw).hexdigest()[:14]
