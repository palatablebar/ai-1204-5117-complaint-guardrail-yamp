"""Public contracts for M3 campaign edition control and optimistic locking."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class StaleEditionConflictError(RuntimeError):
    """Raised when an edition commit fails SQLite WAL optimistic lock verification."""

    def __init__(self, channel_id: str, expected_edition: int, actual_edition: int) -> None:
        self.channel_id = channel_id
        self.expected_edition = expected_edition
        self.actual_edition = actual_edition
        super().__init__(
            f"Stale edition conflict on channel '{channel_id}': "
            f"expected {expected_edition}, current WAL edition is {actual_edition}"
        )


@dataclass(frozen=True)
class ChannelEditionRecord:
    """Committed versioned snapshot state for a push channel in SQLite WAL."""

    channel_id: str
    edition: int
    config_hash: str
    status: str
    active_strategy: str
    reason: str
    updated_at: str
    snapshot_payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel_id": self.channel_id,
            "edition": self.edition,
            "config_hash": self.config_hash,
            "status": self.status,
            "active_strategy": self.active_strategy,
            "reason": self.reason,
            "updated_at": self.updated_at,
            "snapshot_payload": dict(self.snapshot_payload),
        }


@dataclass(frozen=True)
class CacheInvalidationEvent:
    """Record of downstream routing cache eviction triggered by config-hash change."""

    channel_id: str
    evicted_edition: int | None
    evicted_config_hash: str | None
    active_edition: int
    active_config_hash: str
    invalidated: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel_id": self.channel_id,
            "evicted_edition": self.evicted_edition,
            "evicted_config_hash": self.evicted_config_hash,
            "active_edition": self.active_edition,
            "active_config_hash": self.active_config_hash,
            "invalidated": self.invalidated,
        }


@dataclass(frozen=True)
class EditionDiffSummary:
    """Structural diff between two channel editions."""

    channel_id: str
    from_edition: int
    to_edition: int
    hash_changed: bool
    added_campaigns: tuple[str, ...]
    removed_campaigns: tuple[str, ...]
    modified_campaigns: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel_id": self.channel_id,
            "from_edition": self.from_edition,
            "to_edition": self.to_edition,
            "hash_changed": self.hash_changed,
            "added_campaigns": list(self.added_campaigns),
            "removed_campaigns": list(self.removed_campaigns),
            "modified_campaigns": list(self.modified_campaigns),
        }


@dataclass(frozen=True)
class EditionCommitReceipt:
    """Combined receipt returned after WAL CAS commit and routing cache propagation."""

    record: ChannelEditionRecord
    invalidation: CacheInvalidationEvent
    diff: EditionDiffSummary

    def to_dict(self) -> dict[str, Any]:
        return {
            "record": self.record.to_dict(),
            "invalidation": self.invalidation.to_dict(),
            "diff": self.diff.to_dict(),
        }
