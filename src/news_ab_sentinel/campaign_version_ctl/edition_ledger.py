"""WAL edition ledger engine handling optimistic CAS commits and canonical digest diffs."""

from __future__ import annotations

from typing import Any

from news_ab_sentinel.core.push_wal_store import (
    EditionConflictError,
    PushWalStore,
    canonical_config_digest,
)

from .contracts import (
    ChannelEditionRecord,
    EditionDiffSummary,
    StaleEditionConflictError,
)


def canonical_snapshot_body(snapshot_dict: dict[str, Any]) -> dict[str, Any]:
    """Extract canonical routing fields that define a channel configuration digest."""
    bands = sorted(
        snapshot_dict.get("bands", []),
        key=lambda b: (int(b["slot_start"]), int(b["slot_end"]), str(b["campaign_id"])),
    )
    return {
        "channel_id": str(snapshot_dict["channel_id"]),
        "total_slots": int(snapshot_dict["total_slots"]),
        "layer_salt": str(snapshot_dict["layer_salt"]),
        "fallback_strategy": str(snapshot_dict["fallback_strategy"]),
        "bands": [
            {
                "campaign_id": str(b["campaign_id"]),
                "strategy_name": str(b["strategy_name"]),
                "slot_start": int(b["slot_start"]),
                "slot_end": int(b["slot_end"]),
                "start_ts": int(b["start_ts"]),
                "end_ts": int(b["end_ts"]),
                "is_holdback": bool(b.get("is_holdback", False)),
            }
            for b in bands
        ],
    }


def compute_snapshot_digest(snapshot_dict: dict[str, Any]) -> str:
    """Compute SHA-256 digest of the canonical routing specification."""
    return canonical_config_digest(canonical_snapshot_body(snapshot_dict))


def diff_edition_payloads(
    channel_id: str,
    prev_record: ChannelEditionRecord | None,
    next_record: ChannelEditionRecord,
) -> EditionDiffSummary:
    """Compute added, removed, and modified push campaigns between two editions."""
    prev_bands = {}
    if prev_record is not None:
        for item in prev_record.snapshot_payload.get("bands", []):
            prev_bands[str(item["campaign_id"])] = item
    next_bands = {}
    for item in next_record.snapshot_payload.get("bands", []):
        next_bands[str(item["campaign_id"])] = item

    prev_keys = set(prev_bands.keys())
    next_keys = set(next_bands.keys())
    added = tuple(sorted(next_keys - prev_keys))
    removed = tuple(sorted(prev_keys - next_keys))
    modified = tuple(
        sorted(
            cid
            for cid in (prev_keys & next_keys)
            if prev_bands[cid] != next_bands[cid]
        )
    )
    from_edition = prev_record.edition if prev_record is not None else 0
    hash_changed = prev_record is None or prev_record.config_hash != next_record.config_hash
    return EditionDiffSummary(
        channel_id=channel_id,
        from_edition=from_edition,
        to_edition=next_record.edition,
        hash_changed=hash_changed,
        added_campaigns=added,
        removed_campaigns=removed,
        modified_campaigns=modified,
    )


class EditionLedgerEngine:
    """Optimistic-concurrency edition ledger backed by SQLite WAL."""

    def __init__(self, wal_store: PushWalStore) -> None:
        self.wal_store = wal_store

    def read_latest(self, channel_id: str) -> ChannelEditionRecord | None:
        raw = self.wal_store.get_channel_edition(channel_id)
        if raw is None:
            return None
        return self._to_record(raw)

    def read_history(self, channel_id: str) -> list[ChannelEditionRecord]:
        return [self._to_record(row) for row in self.wal_store.list_edition_history(channel_id)]

    def commit_cas(
        self,
        channel_id: str,
        expected_edition: int,
        snapshot_dict: dict[str, Any],
        status: str,
        active_strategy: str,
        reason: str,
    ) -> tuple[ChannelEditionRecord | None, ChannelEditionRecord]:
        """Atomically advance channel edition in SQLite WAL using optimistic revision check."""
        previous = self.read_latest(channel_id)
        canonical_payload = canonical_snapshot_body(snapshot_dict)
        try:
            committed = self.wal_store.compare_and_swap_edition(
                channel_id=channel_id,
                expected_edition=expected_edition,
                payload=canonical_payload,
                status=status,
                active_strategy=active_strategy,
                reason=reason,
            )
        except EditionConflictError as exc:
            raise StaleEditionConflictError(
                channel_id=exc.channel_id,
                expected_edition=exc.expected_edition,
                actual_edition=exc.actual_edition,
            ) from exc
        return previous, self._to_record(committed)

    @staticmethod
    def _to_record(raw: dict[str, Any]) -> ChannelEditionRecord:
        return ChannelEditionRecord(
            channel_id=str(raw["channel_id"]),
            edition=int(raw["edition"]),
            config_hash=str(raw["config_hash"]),
            status=str(raw["status"]),
            active_strategy=str(raw["active_strategy"]),
            reason=str(raw["reason"]),
            updated_at=str(raw["updated_at"]),
            snapshot_payload=dict(raw["payload"]),
        )
