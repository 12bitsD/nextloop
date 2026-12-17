from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from ..contracts import (
    EVENT_SCHEMA_VERSION,
    Event,
    EventType,
    InvariantViolation,
    NewEvent,
    SessionDeletedError,
    SurfaceOp,
    WriterLeaseError,
    canonical_json_str,
    utc_now,
)
from ..events.codec import SURFACE_LOG_INCLUDED_SQL, verify_idempotent_append
from ..events.summary import SessionAttach, SessionSummary
from ..events.upcast import upcast_event, validate_event_schema
from ._sqlite import (
    execute_with_busy_retry,
    offload,
    purge_deleted_bytes,
    write_transaction,
)
from .capabilities import HistoryCheck

_SUMMARY_CACHE_LIMIT = 64
_SYNCHRONOUS_MODES = ("FULL", "NORMAL")


@dataclass
class _CachedSummary:
    """Cached summary plus event identities used to detect external rewrites."""

    summary: SessionSummary
    first_event_id: str = ""
    last_event_id: str = ""


class SQLiteEventStore:
    def __init__(
        self,
        path: str,
        *,
        owner_id: str | None = None,
        lease_seconds: float = 5.0,
        clock: Callable[[], float] = time.time,
        synchronous: str = "FULL",
    ) -> None:
        if owner_id is not None and not owner_id.strip():
            raise ValueError("owner_id must be non-empty")
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        sync_mode = synchronous.strip().upper()
        if sync_mode not in _SYNCHRONOUS_MODES:
            raise ValueError(
                "synchronous must be one of: " + ", ".join(_SYNCHRONOUS_MODES)
            )
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(
            path, check_same_thread=False, isolation_level=None
        )
        self._connection.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._owner_id = owner_id
        self.lease_seconds = lease_seconds if owner_id is not None else None
        self._clock = clock
        self._summary_cache: OrderedDict[str, _CachedSummary] = OrderedDict()
        with self._lock, self._connection:
            self._connection.execute("PRAGMA busy_timeout=5000")
            self._enable_wal(self._connection)
            self._connection.execute(f"PRAGMA synchronous={sync_mode}")
            self._connection.execute(
                """
                CREATE TABLE IF NOT EXISTS session_writers (
                    session_id TEXT PRIMARY KEY,
                    writer_epoch INTEGER NOT NULL
                )
                """
            )
            if self.lease_seconds is not None:
                self._connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS session_leases (
                        session_id TEXT PRIMARY KEY,
                        owner_id TEXT NOT NULL,
                        writer_epoch INTEGER NOT NULL,
                        expires_at REAL NOT NULL
                    )
                    """
                )
            self._connection.execute(
                """
                CREATE TABLE IF NOT EXISTS session_events (
                    session_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    turn INTEGER NOT NULL,
                    step INTEGER NOT NULL,
                    attempt INTEGER NOT NULL,
                    writer_epoch INTEGER NOT NULL,
                    event_id TEXT NOT NULL UNIQUE,
                    event_type TEXT NOT NULL,
                    surface_op TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    schema_version TEXT NOT NULL,
                    PRIMARY KEY (session_id, seq)
                )
                """
            )
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS session_events_surface_idx "
                "ON session_events(session_id, surface_op, seq)"
            )
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS session_events_turn_idx "
                "ON session_events(session_id, turn, step, seq)"
            )

    @staticmethod
    def _enable_wal(connection: sqlite3.Connection) -> None:
        execute_with_busy_retry(connection, "PRAGMA journal_mode=WAL")

    def close(self) -> None:
        with self._lock:
            self._summary_cache.clear()
            self._connection.close()

    @offload
    def session_ids(self) -> Sequence[str]:
        with self._lock:
            query = "SELECT DISTINCT session_id FROM session_events"
            if self._has_tombstone_table_locked():
                query += " WHERE session_id NOT IN (SELECT session_id FROM session_tombstones)"
            rows = self._connection.execute(
                query + " ORDER BY session_id"
            ).fetchall()
            return tuple(str(row["session_id"]) for row in rows)

    def _has_tombstone_table_locked(self) -> bool:
        return (
            self._connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'session_tombstones'"
            ).fetchone()
            is not None
        )

    def _ensure_active_locked(self, session_id: str) -> None:
        if not self._has_tombstone_table_locked():
            return
        row = self._connection.execute(
            "SELECT state FROM session_tombstones WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is not None:
            raise SessionDeletedError(
                f"Session is {row['state']}: {session_id}"
            )

    def _delete_lease_locked(self, session_id: str) -> None:
        exists = self._connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'session_leases'"
        ).fetchone()
        if exists is not None:
            self._connection.execute(
                "DELETE FROM session_leases WHERE session_id = ?", (session_id,)
            )

    @offload
    def delete_session(self, session_id: str) -> None:
        with self._lock:
            self._summary_cache.pop(session_id, None)
            self._connection.execute("PRAGMA secure_delete=ON")
            with write_transaction(self._connection):
                self._connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS session_tombstones (
                        session_id TEXT PRIMARY KEY,
                        state TEXT NOT NULL CHECK(state IN (
                            'deleting', 'deleted'
                        ))
                    )
                    """
                )
                self._connection.execute(
                    "INSERT INTO session_tombstones(session_id, state) VALUES (?, 'deleting') "
                    "ON CONFLICT(session_id) DO NOTHING",
                    (session_id,),
                )
                self._connection.execute(
                    "UPDATE session_writers SET writer_epoch = writer_epoch + 1 "
                    "WHERE session_id = ?",
                    (session_id,),
                )
                self._delete_lease_locked(session_id)
            with write_transaction(self._connection):
                self._connection.execute(
                    "DELETE FROM session_events WHERE session_id = ?",
                    (session_id,),
                )
                self._connection.execute(
                    "DELETE FROM session_writers WHERE session_id = ?",
                    (session_id,),
                )
                if self._has_meta_table_locked():
                    self._connection.execute(
                        "DELETE FROM session_meta WHERE session_id = ?",
                        (session_id,),
                    )
                self._connection.execute(
                    "UPDATE session_tombstones SET state = 'deleted' WHERE session_id = ?",
                    (session_id,),
                )
            purge_deleted_bytes(self._connection)

    @offload
    def attach_writer(
        self,
        session_id: str,
        *,
        force: bool = False,  # bits:allow(BCS004): established API
    ) -> tuple[int, int, int]:
        with self._lock, write_transaction(self._connection):
            epoch, last_seq, last_turn, _ = self._attach_writer_locked(
                session_id, force=force
            )
            return epoch, last_seq, last_turn

    @offload
    def attach_session_writer(
        self, session_id: str, *, input_id: str, content: str
    ) -> SessionAttach | None:
        with self._lock, write_transaction(self._connection):
            self._ensure_active_locked(session_id)
            summary = self._load_summary_locked(session_id)
            if summary.open_turns:
                return None
            replayed = summary.completed_outcome(input_id, content)
            if replayed is not None:
                return SessionAttach(replayed=replayed, approval_pending=False)
            if summary.approval is not None:
                return SessionAttach(replayed=None, approval_pending=True)
            turn = summary.last_turn + 1
            drafts = (
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    turn=turn,
                    step=0,
                    payload={"input_id": input_id, "content": content},
                ),
                NewEvent(EventType.TURN_START, turn=turn, step=0),
            )
            init_seq = summary.last_seq + 1
            # The cached summary is fed in place below; hand the caller an
            # independent snapshot of the pre-attach state.
            snapshot = summary.copy()
            epoch, last_seq, last_turn, _ = self._attach_writer_locked(
                session_id, force=False, initial_events=drafts
            )
            occurred_at = utc_now()
            return SessionAttach(
                replayed=None,
                approval_pending=False,
                epoch=epoch,
                last_seq=last_seq,
                last_turn=last_turn,
                summary=snapshot,
                surface=self._load_surface_locked(session_id),
                initial_committed=tuple(
                    self._event_from_draft(
                        session_id, init_seq + offset, epoch, draft, occurred_at
                    )
                    for offset, draft in enumerate(drafts)
                ),
            )

    @offload
    def attach_writer_checked(
        self,
        session_id: str,
        check: HistoryCheck,
        *,
        # bits:allow(BCS004): established API/test-double signature
        force: bool = False,
        initial_events: Sequence[NewEvent] = (),
    ) -> tuple[int, int, int, Sequence[Event]]:
        with self._lock, write_transaction(self._connection):
            return self._attach_writer_locked(
                session_id,
                force=force,
                check=check,
                initial_events=initial_events,
            )

    # bits:explain(BCS003): transaction state; split risks atomicity; keep I/O
    def _attach_writer_locked(
        self,
        session_id: str,
        *,
        # bits:allow(BCS004): established API/test-double signature
        force: bool,
        check: HistoryCheck | None = None,
        initial_events: Sequence[NewEvent] = (),
    ) -> tuple[int, int, int, Sequence[Event]]:
        self._ensure_active_locked(session_id)
        history: Sequence[Event] = ()
        if check is not None:
            rows = self._connection.execute(
                "SELECT * FROM session_events "
                "WHERE session_id = ? ORDER BY seq",
                (session_id,),
            ).fetchall()
            history = tuple(self._event_from_row(row) for row in rows)
            check(history)
        if self.lease_seconds is not None:
            lease = self._connection.execute(
                "SELECT owner_id, expires_at FROM session_leases WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            now = self._clock()
            if (
                lease is not None
                and lease["owner_id"] != self._owner_id
                and float(lease["expires_at"]) > now
                and not force
            ):
                raise WriterLeaseError(
                    "Another owner holds an unexpired Session lease"
                )
        row = self._connection.execute(
            "SELECT writer_epoch FROM session_writers WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        epoch = (int(row["writer_epoch"]) if row else 0) + 1
        self._connection.execute(
            "INSERT INTO session_writers(session_id, writer_epoch) VALUES (?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET writer_epoch = excluded.writer_epoch",
            (session_id, epoch),
        )
        if self.lease_seconds is not None:
            self._connection.execute(
                "INSERT INTO session_leases(session_id, owner_id, writer_epoch, "
                "expires_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET "
                "owner_id = excluded.owner_id, writer_epoch = excluded.writer_epoch, "
                "expires_at = excluded.expires_at",
                (
                    session_id,
                    self._owner_id,
                    epoch,
                    self._clock() + self.lease_seconds,
                ),
            )
        tail = self._connection.execute(
            "SELECT COALESCE(MAX(seq), 0) AS last_seq, COALESCE(MAX(turn), 0) AS last_turn "
            "FROM session_events WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        last_seq = int(tail["last_seq"])
        last_turn = int(tail["last_turn"])
        summary_state: tuple[SessionSummary, _CachedSummary, bool] | None = None
        if initial_events:
            summary_state = self._summary_locked(session_id)
        for offset, draft in enumerate(initial_events):
            self._connection.execute(
                """
                INSERT INTO session_events (
                    session_id, seq, turn, step, attempt, writer_epoch,
                    event_id, event_type, surface_op, payload_json,
                    occurred_at, schema_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    last_seq + offset + 1,
                    draft.turn,
                    draft.step,
                    draft.attempt,
                    epoch,
                    draft.event_id,
                    draft.event_type.value,
                    draft.surface_op.value,
                    canonical_json_str(draft.payload),
                    utc_now(),
                    EVENT_SCHEMA_VERSION,
                ),
            )
        if initial_events and summary_state is not None:
            summary, entry, dirty = summary_state
            was_empty = summary.last_seq == 0
            occurred_at = utc_now()
            committed = [
                self._event_from_draft(
                    session_id,
                    last_seq + offset + 1,
                    epoch,
                    draft,
                    occurred_at,
                )
                for offset, draft in enumerate(initial_events)
            ]
            changed = summary.feed(committed)
            if committed:
                if was_empty:
                    entry.first_event_id = committed[0].event_id
                entry.last_event_id = committed[-1].event_id
            if changed or dirty:
                self._save_summary_locked(session_id, summary)
            last_seq += len(initial_events)
            last_turn = initial_events[-1].turn
        return epoch, last_seq, last_turn, history

    def invalidate_summary_cache(self, session_id: str | None = None) -> None:
        """Drop cached summaries (one session, or all) so the next read reloads."""
        with self._lock:
            if session_id is None:
                self._summary_cache.clear()
            else:
                self._summary_cache.pop(session_id, None)

    def _load_summary_locked(self, session_id: str) -> SessionSummary:
        summary, _, _ = self._summary_locked(session_id)
        return summary

    def _max_seq_locked(self, session_id: str) -> int:
        row = self._connection.execute(
            "SELECT COALESCE(MAX(seq), 0) AS last_seq "
            "FROM session_events WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return int(row["last_seq"]) if row is not None else 0

    def _event_id_at_locked(self, session_id: str, seq: int) -> str | None:
        row = self._connection.execute(
            "SELECT event_id FROM session_events "
            "WHERE session_id = ? AND seq = ?",
            (session_id, seq),
        ).fetchone()
        return None if row is None else str(row["event_id"])

    def _summary_locked(
        self, session_id: str
    ) -> tuple[SessionSummary, _CachedSummary, bool]:
        """Cached summary with per-session validation and self-healing catch-up.

        Returns ``(summary, entry, dirty)``. Every cache hit is checked
        against the log (``MAX(seq)`` plus the first/tail ``event_id``
        anchors) so external truncation/rewinds and cross-connection deletes
        invalidate the entry instead of serving stale state. ``dirty`` is
        True when the summary was rebuilt or caught up with substantive
        changes, so callers know ``session_meta.summary_json`` must be
        rewritten.
        """
        max_seq = self._max_seq_locked(session_id)
        cached = self._summary_cache.get(session_id)
        dirty = False
        if cached is not None and self._cache_valid_locked(
            session_id, cached, max_seq
        ):
            self._summary_cache.move_to_end(session_id)
            entry = cached
        else:
            self._summary_cache.pop(session_id, None)
            entry, rebuilt = self._load_summary_entry_locked(
                session_id, max_seq
            )
            dirty = rebuilt
        if self._catch_up_summary_locked(session_id, entry):
            dirty = True
        self._remember_summary_locked(session_id, entry)
        return entry.summary, entry, dirty

    def _cache_valid_locked(
        self, session_id: str, entry: _CachedSummary, max_seq: int
    ) -> bool:
        summary = entry.summary
        if max_seq < summary.last_seq:
            return False
        if summary.last_seq == 0:
            return max_seq == 0 and not entry.last_event_id
        tail_id = self._event_id_at_locked(session_id, summary.last_seq)
        if tail_id is None or tail_id != entry.last_event_id:
            return False
        if entry.first_event_id:
            first_id = self._event_id_at_locked(session_id, 1)
            if first_id is None or first_id != entry.first_event_id:
                return False
        return True

    def _load_summary_entry_locked(
        self, session_id: str, max_seq: int
    ) -> tuple[_CachedSummary, bool]:
        if max_seq == 0:
            summary = SessionSummary(session_id)
            return _CachedSummary(summary), False
        if self._has_meta_table_locked():
            row = self._connection.execute(
                "SELECT summary_json FROM session_meta WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is not None:
                persisted: SessionSummary | None
                try:
                    data = json.loads(row["summary_json"])
                    persisted = SessionSummary.from_dict(session_id, data)
                except (TypeError, ValueError, KeyError):
                    # Corrupt or legacy summary_json: rebuild from the log.
                    persisted = None
                if persisted is not None and persisted.last_seq <= max_seq:
                    entry = self._entry_for_summary_locked(
                        session_id, persisted
                    )
                    if entry is not None:
                        return entry, False
        rows = self._connection.execute(
            "SELECT * FROM session_events WHERE session_id = ? ORDER BY seq",
            (session_id,),
        ).fetchall()
        summary = SessionSummary.from_events(
            session_id, [self._event_from_row(r) for r in rows]
        )
        entry = _CachedSummary(
            summary,
            first_event_id=str(rows[0]["event_id"]) if rows else "",
            last_event_id=str(rows[-1]["event_id"]) if rows else "",
        )
        return entry, True

    def _entry_for_summary_locked(
        self, session_id: str, summary: SessionSummary
    ) -> _CachedSummary | None:
        if summary.last_seq == 0:
            return _CachedSummary(summary)
        first_id = self._event_id_at_locked(session_id, 1)
        tail_id = self._event_id_at_locked(session_id, summary.last_seq)
        if first_id is None or tail_id is None:
            return None
        return _CachedSummary(
            summary,
            first_event_id=first_id,
            last_event_id=tail_id,
        )

    def _catch_up_summary_locked(
        self, session_id: str, entry: _CachedSummary
    ) -> bool:
        summary = entry.summary
        rows = self._connection.execute(
            "SELECT * FROM session_events "
            "WHERE session_id = ? AND seq > ? ORDER BY seq",
            (session_id, summary.last_seq),
        ).fetchall()
        if not rows:
            return False
        if summary.last_seq == 0:
            entry.first_event_id = str(rows[0]["event_id"])
        changed = summary.feed([self._event_from_row(r) for r in rows])
        entry.last_event_id = str(rows[-1]["event_id"])
        return changed

    def _remember_summary_locked(
        self, session_id: str, entry: _CachedSummary
    ) -> None:
        self._summary_cache[session_id] = entry
        self._summary_cache.move_to_end(session_id)
        while len(self._summary_cache) > _SUMMARY_CACHE_LIMIT:
            self._summary_cache.popitem(last=False)

    def _has_meta_table_locked(self) -> bool:
        return (
            self._connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'session_meta'"
            ).fetchone()
            is not None
        )

    def _save_summary_locked(
        self, session_id: str, summary: SessionSummary
    ) -> None:
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS session_meta (
                session_id TEXT PRIMARY KEY,
                summary_json TEXT NOT NULL
            )
            """
        )
        self._connection.execute(
            "INSERT INTO session_meta(session_id, summary_json) VALUES (?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET summary_json = excluded.summary_json",
            (
                session_id,
                json.dumps(
                    summary.to_dict(), ensure_ascii=False, separators=(",", ":")
                ),
            ),
        )

    def _check_writer_locked(self, session_id: str, writer_epoch: int) -> None:
        self._ensure_active_locked(session_id)
        row = self._connection.execute(
            "SELECT writer_epoch FROM session_writers WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None or int(row["writer_epoch"]) != writer_epoch:
            raise InvariantViolation("Stale writer_epoch")
        self._check_lease_locked(session_id, writer_epoch)

    def _check_lease_locked(self, session_id: str, writer_epoch: int) -> None:
        if self.lease_seconds is None:
            return
        lease = self._connection.execute(
            "SELECT owner_id, writer_epoch, expires_at FROM session_leases WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if (
            lease is None
            or lease["owner_id"] != self._owner_id
            or int(lease["writer_epoch"]) != writer_epoch
            or float(lease["expires_at"]) <= self._clock()
        ):
            raise InvariantViolation("Stale writer_epoch")

    def _check_writer_and_tail_locked(
        self, session_id: str, writer_epoch: int
    ) -> int:
        self._ensure_active_locked(session_id)
        row = self._connection.execute(
            "SELECT (SELECT writer_epoch FROM session_writers WHERE session_id = ?) "
            "AS writer_epoch, COALESCE(MAX(seq), 0) AS last_seq "
            "FROM session_events WHERE session_id = ?",
            (session_id, session_id),
        ).fetchone()
        if (
            row["writer_epoch"] is None
            or int(row["writer_epoch"]) != writer_epoch
        ):
            raise InvariantViolation("Stale writer_epoch")
        self._check_lease_locked(session_id, writer_epoch)
        return int(row["last_seq"])

    @offload
    def check_writer(self, session_id: str, writer_epoch: int) -> None:
        with self._lock:
            self._check_writer_locked(session_id, writer_epoch)

    @offload
    def renew_writer(self, session_id: str, writer_epoch: int) -> None:
        with self._lock:
            if self.lease_seconds is None:
                self._ensure_active_locked(session_id)
                raise InvariantViolation("Writer leases are not configured")
            with write_transaction(self._connection):
                self._check_writer_locked(session_id, writer_epoch)
                now = self._clock()
                cursor = self._connection.execute(
                    "UPDATE session_leases SET expires_at = ? WHERE session_id = ? "
                    "AND owner_id = ? AND writer_epoch = ? AND expires_at > ?",
                    (
                        now + self.lease_seconds,
                        session_id,
                        self._owner_id,
                        writer_epoch,
                        now,
                    ),
                )
                if cursor.rowcount != 1:
                    raise InvariantViolation("Stale writer_epoch")

    @offload
    def has_writer(self, session_id: str) -> bool:
        with self._lock:
            self._ensure_active_locked(session_id)
            if self.lease_seconds is None:
                return False
            row = self._connection.execute(
                "SELECT 1 FROM session_leases AS lease "
                "JOIN session_writers AS writer "
                "ON lease.session_id = writer.session_id "
                "AND lease.writer_epoch = writer.writer_epoch "
                "WHERE lease.session_id = ? AND lease.owner_id = ? AND lease.expires_at > ?",
                (session_id, self._owner_id, self._clock()),
            ).fetchone()
            return row is not None

    @offload
    def append(
        self,
        session_id: str,
        writer_epoch: int,
        expected_seq: int,
        events: Sequence[NewEvent],
    ) -> Sequence[Event]:
        with self._lock:
            if not events:
                self._ensure_active_locked(session_id)
                return ()
            with write_transaction(self._connection):
                last_seq = self._check_writer_and_tail_locked(
                    session_id, writer_epoch
                )
                if expected_seq != last_seq + 1:
                    existing = []
                    for draft in events:
                        row = self._connection.execute(
                            "SELECT * FROM session_events WHERE session_id = ? AND event_id = ?",
                            (session_id, draft.event_id),
                        ).fetchone()
                        if row is not None:
                            existing.append(
                                self._event_from_row(row, upcast=False)
                            )
                    committed = verify_idempotent_append(existing, events)
                    return committed
                batch_ids = [draft.event_id for draft in events]
                if len(set(batch_ids)) != len(batch_ids):
                    raise InvariantViolation(
                        "Event ID reused with different content"
                    )
                placeholders = ",".join("?" for _ in batch_ids)
                clash = self._connection.execute(
                    "SELECT 1 FROM session_events "
                    f"WHERE session_id = ? AND event_id IN ({placeholders}) "
                    "LIMIT 1",
                    (session_id, *batch_ids),
                ).fetchone()
                if clash is not None:
                    raise InvariantViolation(
                        "Event ID reused with different content"
                    )
                summary, entry, dirty = self._summary_locked(session_id)
                was_empty = summary.last_seq == 0
                committed = []
                rows: list[tuple[object, ...]] = []
                occurred_at = utc_now()
                for offset, draft in enumerate(events):
                    rows.append(
                        (
                            session_id,
                            expected_seq + offset,
                            draft.turn,
                            draft.step,
                            draft.attempt,
                            writer_epoch,
                            draft.event_id,
                            draft.event_type.value,
                            draft.surface_op.value,
                            canonical_json_str(draft.payload),
                            occurred_at,
                            EVENT_SCHEMA_VERSION,
                        )
                    )
                    committed.append(
                        self._event_from_draft(
                            session_id,
                            expected_seq + offset,
                            writer_epoch,
                            draft,
                            occurred_at,
                        )
                    )
                self._connection.executemany(
                    """
                    INSERT INTO session_events (
                        session_id, seq, turn, step, attempt, writer_epoch,
                        event_id, event_type, surface_op, payload_json,
                        occurred_at, schema_version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
                changed = summary.feed(committed)
                if committed:
                    if was_empty:
                        entry.first_event_id = committed[0].event_id
                    entry.last_event_id = committed[-1].event_id
                if changed or dirty:
                    self._save_summary_locked(session_id, summary)
                return committed

    def _read_rows_locked(
        self, statement: str, parameters: Sequence[object]
    ) -> list[sqlite3.Row]:
        if self._connection.in_transaction:
            self._ensure_active_locked(session_id=str(parameters[0]))
            return self._connection.execute(statement, parameters).fetchall()
        with write_transaction(self._connection, immediate=False):
            self._ensure_active_locked(session_id=str(parameters[0]))
            return self._connection.execute(statement, parameters).fetchall()

    def _load_surface_locked(self, session_id: str) -> tuple[Event, ...]:
        epoch_rows = self._read_rows_locked(
            "SELECT * FROM session_events "
            "WHERE session_id = ? AND surface_op = 'epoch' "
            "ORDER BY seq DESC LIMIT 1",
            (session_id,),
        )
        surface_filter = (
            "(surface_op != 'none' "
            f"OR event_type IN ({SURFACE_LOG_INCLUDED_SQL}))"
        )
        if not epoch_rows:
            rows = self._read_rows_locked(
                "SELECT * FROM session_events "
                f"WHERE session_id = ? AND {surface_filter} ORDER BY seq",
                (session_id,),
            )
            return tuple(self._event_from_row(row) for row in rows)
        epoch_event = self._event_from_row(epoch_rows[0])
        retained_from = epoch_event.payload.get("retained_from_seq")
        retained: list[Event] = []
        if isinstance(retained_from, int) and not isinstance(
            retained_from, bool
        ):
            tail_rows = self._read_rows_locked(
                "SELECT * FROM session_events "
                "WHERE session_id = ? AND seq >= ? AND seq < ? "
                f"AND surface_op != 'epoch' AND {surface_filter} "
                "ORDER BY seq",
                (session_id, retained_from, epoch_event.seq),
            )
            retained = [self._event_from_row(row) for row in tail_rows]
        after_rows = self._read_rows_locked(
            "SELECT * FROM session_events "
            f"WHERE session_id = ? AND seq > ? AND {surface_filter} "
            "ORDER BY seq",
            (session_id, epoch_event.seq),
        )
        return (
            epoch_event,
            *retained,
            *(self._event_from_row(row) for row in after_rows),
        )

    @offload
    def load_surface(self, session_id: str) -> Sequence[Event]:
        with self._lock:
            return self._load_surface_locked(session_id)

    @offload
    def load_session_state(
        self, session_id: str
    ) -> tuple[SessionSummary, tuple[Event, ...]] | None:
        with self._lock:
            self._ensure_active_locked(session_id)
            summary = self._load_summary_locked(session_id)
            if summary.open_turns:
                return None
            return summary.copy(), self._load_surface_locked(session_id)

    @offload
    def load_turn_range(
        self, session_id: str, from_turn: int, to_turn: int | None
    ) -> Sequence[Event]:
        with self._lock:
            rows = self._read_rows_locked(
                "SELECT * FROM session_events "
                "WHERE session_id = ? AND turn >= ? "
                "AND (? IS NULL OR turn <= ?) ORDER BY seq",
                (session_id, from_turn, to_turn, to_turn),
            )
            return tuple(self._event_from_row(row) for row in rows)

    @offload
    def load_recovery(self, session_id: str) -> Sequence[Event]:
        with self._lock:
            rows = self._read_rows_locked(
                "SELECT * FROM session_events "
                "WHERE session_id = ? ORDER BY seq",
                (session_id,),
            )
            return tuple(self._event_from_row(row) for row in rows)

    @offload
    def get_event(self, session_id: str, event_id: str) -> Event | None:
        with self._lock:
            rows = self._read_rows_locked(
                "SELECT * FROM session_events WHERE session_id = ? AND event_id = ?",
                (session_id, event_id),
            )
            return self._event_from_row(rows[0]) if rows else None

    @offload
    def last_seq(self, session_id: str) -> int:
        with self._lock:
            rows = self._read_rows_locked(
                "SELECT COALESCE(MAX(seq), 0) AS last_seq FROM session_events WHERE session_id = ?",
                (session_id,),
            )
            return int(rows[0]["last_seq"])

    @staticmethod
    def _event_from_draft(
        session_id: str,
        seq: int,
        writer_epoch: int,
        draft: NewEvent,
        occurred_at: str,
    ) -> Event:
        return Event(
            session_id=session_id,
            seq=seq,
            turn=draft.turn,
            step=draft.step,
            attempt=draft.attempt,
            writer_epoch=writer_epoch,
            event_id=draft.event_id,
            event_type=draft.event_type,
            surface_op=draft.surface_op,
            payload=dict(draft.payload),
            occurred_at=occurred_at,
        )

    @staticmethod
    # bits:allow(BCS004): established API/test-double signature
    def _event_from_row(row: sqlite3.Row, *, upcast: bool = True) -> Event:
        event = Event(
            session_id=row["session_id"],
            seq=row["seq"],
            turn=row["turn"],
            step=row["step"],
            attempt=row["attempt"],
            writer_epoch=row["writer_epoch"],
            event_id=row["event_id"],
            event_type=EventType(row["event_type"]),
            surface_op=SurfaceOp(row["surface_op"]),
            payload=json.loads(row["payload_json"]),
            occurred_at=row["occurred_at"],
            schema_version=row["schema_version"],
        )
        validate_event_schema(event)
        return upcast_event(event) if upcast else event
