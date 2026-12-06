"""Unit tests for M7 push_ab_audit_store."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from news_ab_sentinel.campaign_version_ctl import (
    CampaignVersionControlService,
    ChannelEditionRecord,
)
from news_ab_sentinel.complaint_rate_guard import (
    ComplaintRateGuardService,
    ComplaintStreamFrame,
    GuardrailThresholds,
)
from news_ab_sentinel.core import PushWalStore
from news_ab_sentinel.kill_switch_executor import (
    KillSwitchExecutorService,
    KillSwitchTicket,
)
from news_ab_sentinel.mutex_slot_allocator import (
    CampaignSlotProposal,
    MutexSlotAllocatorService,
)
from news_ab_sentinel.push_ab_audit_store import PushAbAuditStoreService


class TestPushAbAuditStore(unittest.TestCase):
    """Verify zero-overlap audit, conservation checks, ticket provenance, and atomic JSON export."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_m7_audit_")
        self.tmp_dir = Path(self._tmp.name)
        self.wal = PushWalStore(self.tmp_dir / "audit.db")
        self.allocator = MutexSlotAllocatorService(default_total_slots=10000)
        self.version_ctl = CampaignVersionControlService(self.wal, self.allocator)
        self.guard = ComplaintRateGuardService(GuardrailThresholds(min_exposure=200))
        self.kill_switch = KillSwitchExecutorService(
            self.wal, self.version_ctl, self.guard, self.allocator
        )
        self.audit = PushAbAuditStoreService(self.wal)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_reconcile_clean_rollback_chain_passes_all_invariants(self) -> None:
        """Active allocation followed by kill-switch rollback passes zero-overlap, conservation, and chain."""
        self.version_ctl.commit_allocation(
            "flash_audit",
            [
                CampaignSlotProposal("ctrl", "safe_v0", 1000, 5000, weight=0.5),
                CampaignSlotProposal("bad_arm", "burst_v9", 1000, 5000, weight=0.5),
            ],
            expected_edition=0,
        )
        frames = [ComplaintStreamFrame("bad_arm", 1300, 2000, 500, 60, 40)]
        report, outcome = self.kill_switch.monitor_and_protect("flash_audit", frames, 1000, 5000)
        self.assertTrue(outcome.executed)

        latest = self.version_ctl.get_current_edition("flash_audit")
        history = self.version_ctl.get_edition_history("flash_audit")
        tickets = self.kill_switch.list_tickets("flash_audit")

        receipt = self.audit.reconcile_channel(
            edition_record=latest,
            edition_history=history,
            tickets=tickets,
            guardrail_report=report,
            persist=True,
        )
        self.assertTrue(receipt.all_invariants_passed)
        self.assertTrue(receipt.zero_overlap_check.passed)
        self.assertTrue(receipt.conservation_check.passed)
        self.assertTrue(receipt.chain_check.passed)
        self.assertEqual(receipt.conservation_check.peak_allocated_slots, 10000)

    def test_detects_corrupted_overlapping_snapshot(self) -> None:
        """Independent reconciler catches overlapping slot bands even if bypassed upstream."""
        corrupted = ChannelEditionRecord(
            channel_id="flash_bad",
            edition=1,
            config_hash="f" * 64,
            status="ACTIVE",
            active_strategy="corrupt",
            reason="tampered",
            updated_at="2026-12-04T00:00:00+00:00",
            snapshot_payload={
                "channel_id": "flash_bad",
                "total_slots": 10000,
                "layer_salt": "s",
                "fallback_strategy": "safe",
                "bands": [
                    {"campaign_id": "a", "strategy_name": "s1", "slot_start": 0, "slot_end": 6000, "start_ts": 100, "end_ts": 500},
                    {"campaign_id": "b", "strategy_name": "s2", "slot_start": 5500, "slot_end": 9000, "start_ts": 200, "end_ts": 400},
                ],
            },
        )
        receipt = self.audit.reconcile_channel(corrupted, [corrupted], persist=False)
        self.assertFalse(receipt.all_invariants_passed)
        self.assertFalse(receipt.zero_overlap_check.passed)
        self.assertEqual(receipt.zero_overlap_check.max_slot_occupancy, 2)

    def test_detects_slot_conservation_violation_on_rollback_under_allocation(self) -> None:
        """ROLLED_BACK snapshot must conserve 100% of total_slots; partial allocation fails audit."""
        partial_rb = ChannelEditionRecord(
            channel_id="flash_partial",
            edition=1,
            config_hash="e" * 64,
            status="ROLLED_BACK",
            active_strategy="safe_v0",
            reason="partial",
            updated_at="2026-12-04T00:00:00+00:00",
            snapshot_payload={
                "channel_id": "flash_partial",
                "total_slots": 10000,
                "layer_salt": "s",
                "fallback_strategy": "safe_v0",
                "bands": [
                    {"campaign_id": "fb", "strategy_name": "safe_v0", "slot_start": 0, "slot_end": 8000, "start_ts": 100, "end_ts": 500},
                ],
            },
        )
        receipt = self.audit.reconcile_channel(partial_rb, [partial_rb], persist=False)
        self.assertFalse(receipt.conservation_check.passed)
        self.assertFalse(receipt.all_invariants_passed)

    def test_detects_tampered_kill_switch_ticket_hash_mismatch(self) -> None:
        """Ticket whose rollback_config_hash disagrees with WAL edition history fails chain audit."""
        r1 = self.version_ctl.commit_allocation(
            "flash_chain",
            [CampaignSlotProposal("c1", "s1", 100, 500, weight=1.0)],
            expected_edition=0,
        )
        r2 = self.version_ctl.commit_rollback_to_fallback(
            "flash_chain", expected_edition=1, start_ts=100, end_ts=500, fallback_strategy="safe_v0"
        )
        bad_ticket = KillSwitchTicket(
            ticket_id="kst-tampered",
            channel_id="flash_chain",
            source_edition=1,
            rollback_edition=2,
            source_config_hash=r1.record.config_hash,
            rollback_config_hash="0" * 64,
            fallback_strategy="safe_v0",
            severity="CRITICAL",
            trigger_reason="tampered",
            tripped_campaigns=("c1",),
            breach_details=(),
            created_at="2026-12-04T00:00:00+00:00",
        )
        receipt = self.audit.reconcile_channel(
            edition_record=r2.record,
            edition_history=self.version_ctl.get_edition_history("flash_chain"),
            tickets=[bad_ticket],
            persist=False,
        )
        self.assertFalse(receipt.chain_check.passed)
        self.assertTrue(any("rollback_config_hash mismatch" in msg for msg in receipt.chain_check.violation_messages))

    def test_atomic_json_export_verifies_sha256_and_leaves_no_temp_files(self) -> None:
        """Atomic JSON export writes valid JSON, verifies SHA-256, and leaves no stray .tmp files."""
        r1 = self.version_ctl.commit_allocation(
            "flash_exp",
            [CampaignSlotProposal("c1", "s1", 100, 500, weight=1.0)],
            expected_edition=0,
        )
        receipt = self.audit.reconcile_channel(r1.record, [r1.record], persist=True)
        out_file = self.tmp_dir / "exports" / "audit_receipt.json"
        export_report = self.audit.export_receipt_atomic(receipt, out_file)

        self.assertTrue(export_report.verified)
        self.assertTrue(out_file.is_file())
        self.assertEqual(len(export_report.sha256_digest), 64)
        self.assertEqual(list(out_file.parent.glob("*.tmp")), [])

        parsed = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertEqual(parsed["audit_id"], receipt.audit_id)
        self.assertTrue(parsed["all_invariants_passed"])

    def test_wal_audit_persistence_is_idempotent_per_edition(self) -> None:
        """Re-reconciling the same edition does not fail with primary-key collision."""
        r1 = self.version_ctl.commit_allocation(
            "flash_idem",
            [CampaignSlotProposal("c1", "s1", 100, 500, weight=1.0)],
            expected_edition=0,
        )
        rec1 = self.audit.reconcile_channel(r1.record, [r1.record], persist=True)
        rec2 = self.audit.reconcile_channel(r1.record, [r1.record], persist=True)
        self.assertEqual(rec1.audit_id, rec2.audit_id)
        rows = self.audit.list_persisted_audits("flash_idem")
        self.assertEqual(len(rows), 1)


if __name__ == "__main__":
    unittest.main()
