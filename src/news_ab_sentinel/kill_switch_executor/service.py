"""Service facade for M6 automated kill-switch execution and WAL rollback."""

from __future__ import annotations

from typing import Sequence

from news_ab_sentinel.campaign_version_ctl.service import CampaignVersionControlService
from news_ab_sentinel.complaint_rate_guard.contracts import (
    ChannelGuardrailReport,
    ComplaintStreamFrame,
)
from news_ab_sentinel.complaint_rate_guard.service import ComplaintRateGuardService
from news_ab_sentinel.core.push_wal_store import PushWalStore
from news_ab_sentinel.mutex_slot_allocator.service import MutexSlotAllocatorService

from .circuit_breaker import assemble_kill_switch_ticket, evaluate_circuit_breaker
from .contracts import KillSwitchPolicy, KillSwitchTicket, RollbackOutcome


class KillSwitchExecutorService:
    """Trips mutex push domains on complaint breaches and atomically rolls back to safe fallback."""

    def __init__(
        self,
        wal_store: PushWalStore,
        version_ctl: CampaignVersionControlService,
        guard_service: ComplaintRateGuardService,
        slot_allocator: MutexSlotAllocatorService,
        policy: KillSwitchPolicy | None = None,
    ) -> None:
        self.wal_store = wal_store
        self.version_ctl = version_ctl
        self.guard_service = guard_service
        self.slot_allocator = slot_allocator
        self.policy = policy or KillSwitchPolicy()
        self._last_tripped_by_channel: dict[str, int] = {}

    def execute_for_report(
        self,
        guardrail_report: ChannelGuardrailReport,
        window_start_ts: int,
        window_end_ts: int,
        now_ts: int | None = None,
        fallback_strategy: str | None = None,
        force: bool = False,
    ) -> RollbackOutcome:
        """Evaluate a guardrail report and atomically commit fallback edition if tripped."""
        channel_id = guardrail_report.channel_id
        current_edition = self.version_ctl.get_current_edition(channel_id)
        last_ts = self._last_tripped_by_channel.get(channel_id)
        decision = evaluate_circuit_breaker(
            guardrail_report=guardrail_report,
            active_edition=current_edition,
            policy=self.policy,
            last_tripped_ts=last_ts,
            now_ts=now_ts,
            force=force,
        )
        if not decision.should_trip or current_edition is None:
            return RollbackOutcome(decision=decision, executed=False)

        target_fallback = fallback_strategy or self.policy.default_fallback_strategy
        total_slots = int(
            current_edition.snapshot_payload.get("total_slots", self.slot_allocator.default_total_slots)
        )
        layer_salt = str(
            current_edition.snapshot_payload.get("layer_salt", self.slot_allocator.default_salt)
        )
        commit_receipt = self.version_ctl.commit_rollback_to_fallback(
            channel_id=channel_id,
            expected_edition=current_edition.edition,
            start_ts=window_start_ts,
            end_ts=window_end_ts,
            fallback_strategy=target_fallback,
            total_slots=total_slots,
            layer_salt=layer_salt,
            reason=f"kill_switch:{decision.decision_code}:{decision.reason}",
        )
        ticket = assemble_kill_switch_ticket(
            guardrail_report=guardrail_report,
            decision=decision,
            source_edition_record=current_edition,
            rollback_edition_record=commit_receipt.record,
            fallback_strategy=target_fallback,
        )
        self.wal_store.record_kill_switch_ticket(ticket.to_dict())
        if now_ts is not None:
            self._last_tripped_by_channel[channel_id] = now_ts

        return RollbackOutcome(
            decision=decision,
            executed=True,
            ticket=ticket,
            rollback_edition=commit_receipt.record.edition,
            rollback_config_hash=commit_receipt.record.config_hash,
            cache_evicted_hash=commit_receipt.invalidation.evicted_config_hash,
        )

    def monitor_and_protect(
        self,
        channel_id: str,
        frames: Sequence[ComplaintStreamFrame],
        window_start_ts: int,
        window_end_ts: int,
        baseline_campaign_id: str | None = None,
        now_ts: int | None = None,
        fallback_strategy: str | None = None,
    ) -> tuple[ChannelGuardrailReport, RollbackOutcome]:
        """Run M4 guardrail evaluation on the active WAL edition and execute M6 kill switch if needed."""
        current_edition = self.version_ctl.get_current_edition(channel_id)
        if current_edition is None:
            raise ValueError(f"Channel '{channel_id}' has no committed edition in WAL")
        report = self.guard_service.evaluate_for_edition(
            edition_record=current_edition,
            frames=frames,
            baseline_campaign_id=baseline_campaign_id,
            now_ts=now_ts,
        )
        outcome = self.execute_for_report(
            guardrail_report=report,
            window_start_ts=window_start_ts,
            window_end_ts=window_end_ts,
            now_ts=now_ts,
            fallback_strategy=fallback_strategy,
            force=False,
        )
        return report, outcome

    def list_tickets(self, channel_id: str | None = None) -> list[KillSwitchTicket]:
        """Load persisted stop-loss tickets from SQLite WAL."""
        raw_items = self.wal_store.list_kill_switch_tickets(channel_id=channel_id)
        tickets: list[KillSwitchTicket] = []
        for item in raw_items:
            tickets.append(
                KillSwitchTicket(
                    ticket_id=str(item["ticket_id"]),
                    channel_id=str(item["channel_id"]),
                    source_edition=int(item["source_edition"]),
                    rollback_edition=int(item["rollback_edition"]),
                    source_config_hash=str(item["source_config_hash"]),
                    rollback_config_hash=str(item["rollback_config_hash"]),
                    fallback_strategy=str(item["fallback_strategy"]),
                    severity=str(item["severity"]),
                    trigger_reason=str(item["trigger_reason"]),
                    tripped_campaigns=tuple(item.get("tripped_campaigns", [])),
                    breach_details=tuple(item.get("breach_details", [])),
                    created_at=str(item["created_at"]),
                )
            )
        return tickets
