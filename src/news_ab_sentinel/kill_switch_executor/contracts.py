"""Public contracts for M6 automated kill-switch execution and stop-loss tickets."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class KillSwitchPolicy:
    """Operational policy governing circuit-breaker trips and rollback strategy."""

    default_fallback_strategy: str = "editorial_digest_safe_v0"
    cooldown_seconds: int = 900
    auto_rollback_on_critical: bool = True
    allow_critical_cooldown_override: bool = True

    @classmethod
    def from_policy(cls, policy: dict[str, Any]) -> "KillSwitchPolicy":
        defaults = policy.get("channel_defaults", {})
        ks = policy.get("kill_switch", {})
        return cls(
            default_fallback_strategy=str(
                defaults.get("default_fallback_strategy", "editorial_digest_safe_v0")
            ),
            cooldown_seconds=int(ks.get("cooldown_seconds", 900)),
            auto_rollback_on_critical=bool(ks.get("auto_rollback_on_critical", True)),
            allow_critical_cooldown_override=True,
        )


@dataclass(frozen=True)
class KillSwitchDecision:
    """Decision record explaining whether a guardrail report triggers a channel kill switch."""

    channel_id: str
    should_trip: bool
    decision_code: str
    severity: str
    reason: str
    tripped_campaigns: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel_id": self.channel_id,
            "should_trip": self.should_trip,
            "decision_code": self.decision_code,
            "severity": self.severity,
            "reason": self.reason,
            "tripped_campaigns": list(self.tripped_campaigns),
        }


@dataclass(frozen=True)
class KillSwitchTicket:
    """Immutable stop-loss ticket persisted after atomic channel rollback."""

    ticket_id: str
    channel_id: str
    source_edition: int
    rollback_edition: int
    source_config_hash: str
    rollback_config_hash: str
    fallback_strategy: str
    severity: str
    trigger_reason: str
    tripped_campaigns: tuple[str, ...]
    breach_details: tuple[str, ...]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "channel_id": self.channel_id,
            "source_edition": self.source_edition,
            "rollback_edition": self.rollback_edition,
            "source_config_hash": self.source_config_hash,
            "rollback_config_hash": self.rollback_config_hash,
            "fallback_strategy": self.fallback_strategy,
            "severity": self.severity,
            "trigger_reason": self.trigger_reason,
            "tripped_campaigns": list(self.tripped_campaigns),
            "breach_details": list(self.breach_details),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class RollbackOutcome:
    """Full execution result of evaluating and optionally tripping a channel kill switch."""

    decision: KillSwitchDecision
    executed: bool
    ticket: KillSwitchTicket | None = None
    rollback_edition: int | None = None
    rollback_config_hash: str | None = None
    cache_evicted_hash: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision.to_dict(),
            "executed": self.executed,
            "ticket": None if self.ticket is None else self.ticket.to_dict(),
            "rollback_edition": self.rollback_edition,
            "rollback_config_hash": self.rollback_config_hash,
            "cache_evicted_hash": self.cache_evicted_hash,
        }
