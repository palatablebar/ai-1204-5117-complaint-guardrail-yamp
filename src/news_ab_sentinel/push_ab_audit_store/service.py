"""Service facade for M7 persistent audit ledger and atomic JSON export."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from news_ab_sentinel.campaign_version_ctl.contracts import ChannelEditionRecord
from news_ab_sentinel.complaint_rate_guard.contracts import ChannelGuardrailReport
from news_ab_sentinel.core.push_wal_store import PushWalStore, write_json_atomic
from news_ab_sentinel.cuped_lift_estimator.contracts import CupedEstimateResult
from news_ab_sentinel.kill_switch_executor.contracts import KillSwitchTicket

from .contracts import AuditLedgerReceipt, ExportVerificationReport
from .reconciler import (
    audit_edition_and_ticket_chain,
    audit_slot_conservation,
    audit_zero_overlap_invariants,
    build_audit_id,
)


class PushAbAuditStoreService:
    """Reconciles mutex slot invariants, persists WAL audit receipts, and exports atomic JSON."""

    def __init__(self, wal_store: PushWalStore) -> None:
        self.wal_store = wal_store

    def reconcile_channel(
        self,
        edition_record: ChannelEditionRecord,
        edition_history: Sequence[ChannelEditionRecord],
        tickets: Sequence[KillSwitchTicket] = (),
        guardrail_report: ChannelGuardrailReport | None = None,
        cuped_result: CupedEstimateResult | None = None,
        require_full_allocation: bool = False,
        persist: bool = True,
    ) -> AuditLedgerReceipt:
        """Run full zero-overlap, conservation, and ticket-chain reconciliation for a channel."""
        zero_overlap = audit_zero_overlap_invariants(edition_record.snapshot_payload)
        full_req = require_full_allocation or (edition_record.status == "ROLLED_BACK")
        conservation = audit_slot_conservation(
            edition_record.snapshot_payload,
            require_full_allocation=full_req,
        )
        chain = audit_edition_and_ticket_chain(edition_history, tickets)
        all_ok = zero_overlap.passed and conservation.passed and chain.passed
        audit_id = build_audit_id(
            channel_id=edition_record.channel_id,
            edition=edition_record.edition,
            config_hash=edition_record.config_hash,
        )
        created_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        receipt = AuditLedgerReceipt(
            audit_id=audit_id,
            channel_id=edition_record.channel_id,
            edition=edition_record.edition,
            config_hash=edition_record.config_hash,
            status=edition_record.status,
            zero_overlap_check=zero_overlap,
            conservation_check=conservation,
            chain_check=chain,
            all_invariants_passed=all_ok,
            created_at=created_at,
            guardrail_summary=None if guardrail_report is None else guardrail_report.to_dict(),
            cuped_summary=None if cuped_result is None else cuped_result.to_dict(),
            tickets=tuple(t.to_dict() for t in tickets),
        )
        if persist:
            existing = {r["audit_id"] for r in self.wal_store.list_audit_snapshots(edition_record.channel_id)}
            if receipt.audit_id not in existing:
                self.wal_store.record_audit_snapshot(receipt.to_dict())
        return receipt

    def export_receipt_atomic(
        self,
        receipt: AuditLedgerReceipt,
        output_path: str | Path,
    ) -> ExportVerificationReport:
        """Write an audit receipt atomically to JSON and verify its on-disk SHA-256 integrity."""
        written_path = write_json_atomic(output_path, receipt.to_dict())
        raw_bytes = written_path.read_bytes()
        digest = hashlib.sha256(raw_bytes).hexdigest()
        decoded = json.loads(raw_bytes.decode("utf-8"))
        verified = (
            decoded.get("audit_id") == receipt.audit_id
            and decoded.get("config_hash") == receipt.config_hash
            and int(decoded.get("edition", -1)) == receipt.edition
            and bool(decoded.get("all_invariants_passed")) == receipt.all_invariants_passed
        )
        return ExportVerificationReport(
            export_path=str(written_path),
            bytes_written=len(raw_bytes),
            sha256_digest=digest,
            verified=verified,
            audit_id=receipt.audit_id,
        )

    def list_persisted_audits(self, channel_id: str | None = None) -> list[dict[str, Any]]:
        """Read persisted audit receipts from SQLite WAL."""
        return self.wal_store.list_audit_snapshots(channel_id=channel_id)
