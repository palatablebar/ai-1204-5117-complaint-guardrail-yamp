"""SQLite WAL storage engine with optimistic revision CAS and atomic JSON export."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


class EditionConflictError(RuntimeError):
    """Raised when an optimistic-lock edition update encounters a stale version."""

    def __init__(self, channel_id: str, expected_edition: int, actual_edition: int) -> None:
        self.channel_id = channel_id
        self.expected_edition = expected_edition
        self.actual_edition = actual_edition
        super().__init__(
            f"Optimistic lock conflict on channel '{channel_id}': "
            f"expected edition {expected_edition}, found {actual_edition}"
        )


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp with second precision."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def canonical_config_digest(payload: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hex digest for a JSON-serializable payload."""
    serialized = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def write_json_atomic(destination: str | Path, payload: dict[str, Any]) -> Path:
    """Atomically write JSON to disk via temp file + fsync + os.replace."""
    dest_path = Path(destination)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest_path.name}.",
        suffix=".tmp",
        dir=str(dest_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return dest_path


class PushWalStore:
    """SQLite WAL state store for channel editions, kill-switch tickets, and audit logs."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @contextmanager
    def _immediate_tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._immediate_tx() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS channel_editions (
                    channel_id TEXT PRIMARY KEY,
                    edition INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    active_strategy TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS edition_history (
                    seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel_id TEXT NOT NULL,
                    edition INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    active_strategy TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(channel_id, edition)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS kill_switch_tickets (
                    ticket_id TEXT PRIMARY KEY,
                    channel_id TEXT NOT NULL,
                    source_edition INTEGER NOT NULL,
                    rollback_edition INTEGER NOT NULL,
                    source_config_hash TEXT NOT NULL,
                    rollback_config_hash TEXT NOT NULL,
                    fallback_strategy TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    trigger_reason TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_snapshots (
                    audit_id TEXT PRIMARY KEY,
                    channel_id TEXT NOT NULL,
                    edition INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    zero_overlap_ok INTEGER NOT NULL,
                    slot_conservation_ok INTEGER NOT NULL,
                    total_slots INTEGER NOT NULL,
                    allocated_slots INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )

    def journal_mode(self) -> str:
        """Inspect active SQLite journal mode (expects 'wal' for file DBs)."""
        conn = self._connect()
        try:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else ""
        finally:
            conn.close()

    def get_channel_edition(self, channel_id: str) -> dict[str, Any] | None:
        """Fetch latest committed edition row for a push channel."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM channel_editions WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            if row is None:
                return None
            return self._decode_edition_row(row)
        finally:
            conn.close()

    def list_edition_history(self, channel_id: str) -> list[dict[str, Any]]:
        """Return ordered edition history for a push channel."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM edition_history WHERE channel_id = ? ORDER BY edition ASC",
                (channel_id,),
            ).fetchall()
            return [self._decode_edition_row(row) for row in rows]
        finally:
            conn.close()

    def compare_and_swap_edition(
        self,
        channel_id: str,
        expected_edition: int,
        payload: dict[str, Any],
        status: str,
        active_strategy: str,
        reason: str,
    ) -> dict[str, Any]:
        """Atomically increment channel edition when expected_edition matches current WAL state."""
        if expected_edition < 0:
            raise ValueError("expected_edition must be non-negative")
        now_ts = utc_now_iso()
        config_hash = canonical_config_digest(payload)
        serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        with self._immediate_tx() as conn:
            row = conn.execute(
                "SELECT edition FROM channel_editions WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            current_edition = int(row["edition"]) if row is not None else 0
            if current_edition != expected_edition:
                raise EditionConflictError(channel_id, expected_edition, current_edition)
            next_edition = current_edition + 1
            if row is None:
                conn.execute(
                    """
                    INSERT INTO channel_editions (
                        channel_id, edition, config_hash, status,
                        active_strategy, payload_json, reason, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        channel_id,
                        next_edition,
                        config_hash,
                        status,
                        active_strategy,
                        serialized,
                        reason,
                        now_ts,
                    ),
                )
            else:
                cursor = conn.execute(
                    """
                    UPDATE channel_editions
                    SET edition = ?, config_hash = ?, status = ?,
                        active_strategy = ?, payload_json = ?, reason = ?, updated_at = ?
                    WHERE channel_id = ? AND edition = ?
                    """,
                    (
                        next_edition,
                        config_hash,
                        status,
                        active_strategy,
                        serialized,
                        reason,
                        now_ts,
                        channel_id,
                        expected_edition,
                    ),
                )
                if cursor.rowcount != 1:
                    raise EditionConflictError(channel_id, expected_edition, current_edition)
            conn.execute(
                """
                INSERT INTO edition_history (
                    channel_id, edition, config_hash, status,
                    active_strategy, payload_json, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    channel_id,
                    next_edition,
                    config_hash,
                    status,
                    active_strategy,
                    serialized,
                    reason,
                    now_ts,
                ),
            )
            return {
                "channel_id": channel_id,
                "edition": next_edition,
                "config_hash": config_hash,
                "status": status,
                "active_strategy": active_strategy,
                "payload": payload,
                "reason": reason,
                "updated_at": now_ts,
            }

    def record_kill_switch_ticket(self, ticket: dict[str, Any]) -> dict[str, Any]:
        """Persist an immutable stop-loss kill-switch ticket into SQLite WAL."""
        now_ts = ticket.get("created_at") or utc_now_iso()
        serialized = json.dumps(ticket, sort_keys=True, ensure_ascii=False)
        with self._immediate_tx() as conn:
            conn.execute(
                """
                INSERT INTO kill_switch_tickets (
                    ticket_id, channel_id, source_edition, rollback_edition,
                    source_config_hash, rollback_config_hash, fallback_strategy,
                    severity, trigger_reason, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ticket["ticket_id"],
                    ticket["channel_id"],
                    int(ticket["source_edition"]),
                    int(ticket["rollback_edition"]),
                    ticket["source_config_hash"],
                    ticket["rollback_config_hash"],
                    ticket["fallback_strategy"],
                    ticket["severity"],
                    ticket["trigger_reason"],
                    serialized,
                    now_ts,
                ),
            )
        return ticket

    def list_kill_switch_tickets(self, channel_id: str | None = None) -> list[dict[str, Any]]:
        """List persisted kill-switch tickets optionally filtered by channel."""
        conn = self._connect()
        try:
            if channel_id:
                rows = conn.execute(
                    "SELECT payload_json FROM kill_switch_tickets WHERE channel_id = ? ORDER BY created_at ASC",
                    (channel_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT payload_json FROM kill_switch_tickets ORDER BY created_at ASC"
                ).fetchall()
            return [json.loads(r["payload_json"]) for r in rows]
        finally:
            conn.close()

    def record_audit_snapshot(self, audit_record: dict[str, Any]) -> dict[str, Any]:
        """Persist a verified audit receipt in SQLite WAL."""
        now_ts = audit_record.get("created_at") or utc_now_iso()
        serialized = json.dumps(audit_record, sort_keys=True, ensure_ascii=False)
        with self._immediate_tx() as conn:
            conn.execute(
                """
                INSERT INTO audit_snapshots (
                    audit_id, channel_id, edition, config_hash,
                    zero_overlap_ok, slot_conservation_ok, total_slots,
                    allocated_slots, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    audit_record["audit_id"],
                    audit_record["channel_id"],
                    int(audit_record["edition"]),
                    audit_record["config_hash"],
                    1 if audit_record["zero_overlap_ok"] else 0,
                    1 if audit_record["slot_conservation_ok"] else 0,
                    int(audit_record["total_slots"]),
                    int(audit_record["allocated_slots"]),
                    serialized,
                    now_ts,
                ),
            )
        return audit_record

    def list_audit_snapshots(self, channel_id: str | None = None) -> list[dict[str, Any]]:
        """List persisted audit receipts."""
        conn = self._connect()
        try:
            if channel_id:
                rows = conn.execute(
                    "SELECT payload_json FROM audit_snapshots WHERE channel_id = ? ORDER BY created_at ASC",
                    (channel_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT payload_json FROM audit_snapshots ORDER BY created_at ASC"
                ).fetchall()
            return [json.loads(r["payload_json"]) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def _decode_edition_row(row: sqlite3.Row) -> dict[str, Any]:
        ts_field = row["updated_at"] if "updated_at" in row.keys() else row["created_at"]
        return {
            "channel_id": row["channel_id"],
            "edition": int(row["edition"]),
            "config_hash": row["config_hash"],
            "status": row["status"],
            "active_strategy": row["active_strategy"],
            "payload": json.loads(row["payload_json"]),
            "reason": row["reason"],
            "updated_at": ts_field,
        }
