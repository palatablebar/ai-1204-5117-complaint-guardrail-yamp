"""Public contracts for M7 persistent audit ledger and invariant reconciliation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ZeroOverlapAuditCheck:
    """Result of independent slot zero-overlap verification across all active windows."""

    passed: bool
    checked_timestamps: int
    max_slot_occupancy: int
    violation_messages: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "checked_timestamps": self.checked_timestamps,
            "max_slot_occupancy": self.max_slot_occupancy,
            "violation_messages": list(self.violation_messages),
        }


@dataclass(frozen=True)
class SlotConservationCheck:
    """Result of slot count conservation audit across active windows."""

    passed: bool
    total_slots: int
    peak_allocated_slots: int
    min_allocated_slots: int
    unallocated_at_peak: int
    violation_messages: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "total_slots": self.total_slots,
            "peak_allocated_slots": self.peak_allocated_slots,
            "min_allocated_slots": self.min_allocated_slots,
            "unallocated_at_peak": self.unallocated_at_peak,
            "violation_messages": list(self.violation_messages),
        }


@dataclass(frozen=True)
class EditionChainCheck:
    """Result of WAL edition monotonicity and kill-switch ticket provenance linkage audit."""

    passed: bool
    edition_count: int
    latest_edition: int
    ticket_count: int
    violation_messages: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "edition_count": self.edition_count,
            "latest_edition": self.latest_edition,
            "ticket_count": self.ticket_count,
            "violation_messages": list(self.violation_messages),
        }


@dataclass(frozen=True)
class AuditLedgerReceipt:
    """Persisted reconciliation receipt stored in SQLite WAL and exportable as atomic JSON."""

    audit_id: str
    channel_id: str
    edition: int
    config_hash: str
    status: str
    zero_overlap_check: ZeroOverlapAuditCheck
    conservation_check: SlotConservationCheck
    chain_check: EditionChainCheck
    all_invariants_passed: bool
    created_at: str
    guardrail_summary: dict[str, Any] | None = None
    cuped_summary: dict[str, Any] | None = None
    tickets: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "channel_id": self.channel_id,
            "edition": self.edition,
            "config_hash": self.config_hash,
            "status": self.status,
            "zero_overlap_ok": self.zero_overlap_check.passed,
            "slot_conservation_ok": self.conservation_check.passed,
            "total_slots": self.conservation_check.total_slots,
            "allocated_slots": self.conservation_check.peak_allocated_slots,
            "all_invariants_passed": self.all_invariants_passed,
            "zero_overlap_check": self.zero_overlap_check.to_dict(),
            "conservation_check": self.conservation_check.to_dict(),
            "chain_check": self.chain_check.to_dict(),
            "guardrail_summary": self.guardrail_summary,
            "cuped_summary": self.cuped_summary,
            "tickets": list(self.tickets),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class ExportVerificationReport:
    """Verification report confirming atomic JSON export integrity on disk."""

    export_path: str
    bytes_written: int
    sha256_digest: str
    verified: bool
    audit_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "export_path": self.export_path,
            "bytes_written": self.bytes_written,
            "sha256_digest": self.sha256_digest,
            "verified": self.verified,
            "audit_id": self.audit_id,
        }
