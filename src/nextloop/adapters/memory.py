from __future__ import annotations

import asyncio
import copy
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, NoReturn

from ..contracts import (
    Event,
    InvariantViolation,
    NewEvent,
    SessionDeletedError,
    SurfaceOp,
    WriterLeaseError,
    utc_now,
)
from ..events.codec import is_surface_event, verify_idempotent_append
from ..events.summary import SessionAttach, SessionSummary
from ..events.upcast import upcast_event
from .capabilities import HistoryCheck


def _immutable_error(*args: Any, **kwargs: Any) -> NoReturn:
    raise TypeError("Committed Event payloads are immutable")


class _FrozenDict(dict[str, Any]):
    __setitem__ = _immutable_error
    __delitem__ = _immutable_error
    __ior__ = _immutable_error
    clear = _immutable_error
    pop = _immutable_error
    popitem = _immutable_error
    setdefault = _immutable_error
    update = _immutable_error

    def __reduce__(self) -> tuple[Any, ...]:
        return dict, (), None, None, iter(self.items())


class _FrozenList(list[Any]):
    __setitem__ = _immutable_error
    __delitem__ = _immutable_error
    __iadd__ = _immutable_error
    __imul__ = _immutable_error
    append = _immutable_error
    clear = _immutable_error
    extend = _immutable_error
    insert = _immutable_error
    pop = _immutable_error
    remove = _immutable_error
    reverse = _immutable_error
    sort = _immutable_error

    def __reduce__(self) -> tuple[Any, ...]:
        return list, (list(self),)


def _freeze(value: Any) -> Any:
    if isinstance(value, dict):
        return _FrozenDict({str(k): _freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return _FrozenList([_freeze(v) for v in value])
    if isinstance(value, tuple):
        return tuple(_freeze(v) for v in value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return copy.deepcopy(value)


@dataclass
class _Lease:
    owner_id: str
    writer_epoch: int
    expires_at: float


class InMemoryEventStore:
    def __init__(
        self,
        *,
        owner_id: str | None = None,
        lease_seconds: float = 5.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if owner_id is not None and not owner_id.strip():
            raise ValueError("owner_id must be non-empty")
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        self._events: dict[str, list[Event]] = defaultdict(list)
        self._event_ids: dict[str, dict[str, Event]] = defaultdict(dict)
        self._summaries: dict[str, SessionSummary] = {}
        self._epochs: dict[str, int] = defaultdict(int)
        self._leases: dict[str, _Lease] = {}
        self._deleted: set[str] = set()
        self._lock = asyncio.Lock()
        self._owner_id = owner_id
        self.lease_seconds = lease_seconds if owner_id is not None else None
        self._clock = clock

    def _summary(self, session_id: str) -> SessionSummary:
        summary = self._summaries.get(session_id)
        if summary is None:
            summary = SessionSummary(session_id)
            self._summaries[session_id] = summary
        return summary

    def _record_committed(
        self, session_id: str, committed: Sequence[Event]
    ) -> None:
        self._events[session_id].extend(committed)
        self._event_ids[session_id].update(
            (event.event_id, event) for event in committed
        )
        self._summary(session_id).feed(committed)

    async def session_ids(self) -> Sequence[str]:
        async with self._lock:
            return tuple(
                sorted(
                    session
                    for session, events in self._events.items()
                    if events and session not in self._deleted
                )
            )

    async def delete_session(self, session_id: str) -> None:
        async with self._lock:
            self._deleted.add(session_id)
            self._events.pop(session_id, None)
            self._event_ids.pop(session_id, None)
            self._summaries.pop(session_id, None)
            self._epochs.pop(session_id, None)
            self._leases.pop(session_id, None)

    def _ensure_active(self, session_id: str) -> None:
        if session_id in self._deleted:
            raise SessionDeletedError(f"Session is deleted: {session_id}")

    async def attach_writer(
        self,
        session_id: str,
        *,
        force: bool = False,  # bits:allow(BCS004): established API
    ) -> tuple[int, int, int]:
        epoch, last_seq, last_turn, _ = await self._attach_writer(
            session_id, force=force
        )
        return epoch, last_seq, last_turn

    async def attach_session_writer(
        self,
        session_id: str,
        *,
        input_id: str,
        content: str,
    ) -> SessionAttach | None:
        async with self._lock:
            self._ensure_active(session_id)
            summary = self._summary(session_id)
            if summary.open_turns:
                return None
            replayed = summary.completed_outcome(input_id, content)
            if replayed is not None:
                return SessionAttach(replayed=replayed, approval_pending=False)
            if summary.approval is not None:
                return SessionAttach(replayed=None, approval_pending=True)
            if self.lease_seconds is not None:
                lease = self._leases.get(session_id)
                if (
                    lease is not None
                    and lease.owner_id != self._owner_id
                    and lease.expires_at > self._clock()
                ):
                    raise WriterLeaseError(
                        "Another owner holds an unexpired Session lease"
                    )
                self._leases[session_id] = _Lease(
                    self._owner_id or "",
                    self._epochs[session_id] + 1,
                    self._clock() + self.lease_seconds,
                )
            self._epochs[session_id] += 1
            epoch = self._epochs[session_id]
            turn = summary.last_turn + 1
            first_seq = len(self._events[session_id]) + 1
            occurred_at = utc_now()
            from ..contracts import EventType

            drafts = (
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    turn=turn,
                    step=0,
                    payload={"input_id": input_id, "content": content},
                ),
                NewEvent(EventType.TURN_START, turn=turn, step=0),
            )
            committed = [
                Event(
                    session_id=session_id,
                    seq=first_seq + offset,
                    turn=draft.turn,
                    step=draft.step,
                    attempt=0,
                    writer_epoch=epoch,
                    event_id=draft.event_id,
                    event_type=draft.event_type,
                    surface_op=draft.surface_op,
                    payload=_freeze(dict(draft.payload)),
                    occurred_at=occurred_at,
                )
                for offset, draft in enumerate(drafts)
            ]
            self._record_committed(session_id, committed)
            last_seq = committed[-1].seq
        surface = tuple(await self.load_surface(session_id))
        return SessionAttach(
            replayed=None,
            approval_pending=False,
            epoch=epoch,
            last_seq=last_seq,
            last_turn=turn,
            summary=summary,
            surface=surface,
            initial_committed=tuple(committed),
        )

    async def attach_writer_checked(
        self,
        session_id: str,
        check: HistoryCheck,
        *,
        # bits:allow(BCS004): established API/test-double signature
        force: bool = False,
        initial_events: Sequence[NewEvent] = (),
    ) -> tuple[int, int, int, Sequence[Event]]:
        return await self._attach_writer(
            session_id, force=force, check=check, initial_events=initial_events
        )

    async def _attach_writer(
        self,
        session_id: str,
        *,
        # bits:allow(BCS004): established API/test-double signature
        force: bool,
        check: HistoryCheck | None = None,
        initial_events: Sequence[NewEvent] = (),
    ) -> tuple[int, int, int, Sequence[Event]]:
        async with self._lock:
            self._ensure_active(session_id)
            history: Sequence[Event] = ()
            if check is not None:
                history = tuple(
                    upcast_event(event) for event in self._events[session_id]
                )
                check(history)
            if self.lease_seconds is not None:
                lease = self._leases.get(session_id)
                if (
                    lease is not None
                    and lease.owner_id != self._owner_id
                    and lease.expires_at > self._clock()
                    and not force
                ):
                    raise WriterLeaseError(
                        "Another owner holds an unexpired Session lease"
                    )
                self._leases[session_id] = _Lease(
                    self._owner_id or "",
                    self._epochs[session_id] + 1,
                    self._clock() + self.lease_seconds,
                )
            self._epochs[session_id] += 1
            events = self._events[session_id]
            if initial_events:
                first_seq = len(events) + 1
                occurred_at = utc_now()
                committed = [
                    Event(
                        session_id=session_id,
                        seq=first_seq + offset,
                        turn=draft.turn,
                        step=draft.step,
                        attempt=draft.attempt,
                        writer_epoch=self._epochs[session_id],
                        event_id=draft.event_id,
                        event_type=draft.event_type,
                        surface_op=draft.surface_op,
                        payload=_freeze(dict(draft.payload)),
                        occurred_at=occurred_at,
                    )
                    for offset, draft in enumerate(initial_events)
                ]
                if any(
                    event.event_id in self._event_ids[session_id]
                    for event in committed
                ):
                    raise InvariantViolation(
                        "Event ID reused with different content"
                    )
                self._record_committed(session_id, committed)
            last_turn = (
                self._summaries[session_id].last_turn
                if session_id in self._summaries
                else 0
            )
            return self._epochs[session_id], len(events), last_turn, history

    def _check_writer_locked(self, session_id: str, writer_epoch: int) -> None:
        self._ensure_active(session_id)
        if self.lease_seconds is None:
            if self._epochs[session_id] != writer_epoch:
                raise InvariantViolation("Stale writer_epoch")
            return
        lease = self._leases.get(session_id)
        if (
            lease is None
            or lease.owner_id != self._owner_id
            or lease.writer_epoch != writer_epoch
            or lease.expires_at <= self._clock()
        ):
            raise InvariantViolation("Stale writer_epoch")

    async def check_writer(self, session_id: str, writer_epoch: int) -> None:
        async with self._lock:
            self._check_writer_locked(session_id, writer_epoch)

    async def renew_writer(self, session_id: str, writer_epoch: int) -> None:
        async with self._lock:
            if self.lease_seconds is None:
                self._ensure_active(session_id)
                raise InvariantViolation("Writer leases are not configured")
            self._check_writer_locked(session_id, writer_epoch)
            self._leases[session_id].expires_at = (
                self._clock() + self.lease_seconds
            )

    async def has_writer(self, session_id: str) -> bool:
        async with self._lock:
            self._ensure_active(session_id)
            if self.lease_seconds is None:
                return False
            try:
                lease = self._leases[session_id]
            except KeyError:
                return False
            return (
                lease.owner_id == self._owner_id
                and lease.expires_at > self._clock()
            )

    async def append(
        self,
        session_id: str,
        writer_epoch: int,
        expected_seq: int,
        events: Sequence[NewEvent],
    ) -> Sequence[Event]:
        async with self._lock:
            self._check_writer_locked(session_id, writer_epoch)
            existing = self._events[session_id]
            if expected_seq != len(existing) + 1:
                return self._idempotent(existing, events)
            known_ids = self._event_ids[session_id]
            batch_ids: set[str] = set()
            committed = []
            occurred_at = utc_now()
            for offset, draft in enumerate(events):
                if draft.event_id in known_ids or draft.event_id in batch_ids:
                    raise InvariantViolation(
                        "Event ID reused with different content"
                    )
                batch_ids.add(draft.event_id)
                committed.append(
                    Event(
                        session_id=session_id,
                        seq=expected_seq + offset,
                        turn=draft.turn,
                        step=draft.step,
                        attempt=draft.attempt,
                        writer_epoch=writer_epoch,
                        event_id=draft.event_id,
                        event_type=draft.event_type,
                        surface_op=draft.surface_op,
                        payload=_freeze(dict(draft.payload)),
                        occurred_at=occurred_at,
                    )
                )
            self._record_committed(session_id, committed)
            return committed

    async def load_surface(self, session_id: str) -> Sequence[Event]:
        async with self._lock:
            self._ensure_active(session_id)
            return self._surface_locked(session_id)

    def _surface_locked(self, session_id: str) -> tuple[Event, ...]:
        events = self._events[session_id]
        epoch_event = next(
            (e for e in reversed(events) if e.surface_op == SurfaceOp.EPOCH),
            None,
        )
        if epoch_event is None:
            return tuple(
                upcast_event(event)
                for event in events
                if is_surface_event(event.event_type, event.surface_op)
            )
        retained_from = epoch_event.payload.get("retained_from_seq")
        retained: list[Event] = []
        if isinstance(retained_from, int) and not isinstance(
            retained_from, bool
        ):
            retained = [
                upcast_event(event)
                for event in events
                if retained_from <= event.seq < epoch_event.seq
                and event.surface_op != SurfaceOp.EPOCH
                and is_surface_event(event.event_type, event.surface_op)
            ]
        return (
            upcast_event(epoch_event),
            *retained,
            *(
                upcast_event(event)
                for event in events
                if event.seq > epoch_event.seq
                and is_surface_event(event.event_type, event.surface_op)
            ),
        )

    async def load_recovery(self, session_id: str) -> Sequence[Event]:
        async with self._lock:
            self._ensure_active(session_id)
            return tuple(
                upcast_event(event) for event in self._events[session_id]
            )

    async def load_session_state(
        self, session_id: str
    ) -> tuple[SessionSummary, tuple[Event, ...]] | None:
        async with self._lock:
            self._ensure_active(session_id)
            summary = self._summary(session_id)
            if summary.open_turns:
                return None
            return summary, self._surface_locked(session_id)

    async def load_turn_range(
        self, session_id: str, from_turn: int, to_turn: int | None
    ) -> Sequence[Event]:
        async with self._lock:
            self._ensure_active(session_id)
            return tuple(
                upcast_event(event)
                for event in self._events[session_id]
                if event.turn >= from_turn
                and (to_turn is None or event.turn <= to_turn)
            )

    @staticmethod
    def _idempotent(
        existing: list[Event], drafts: Sequence[NewEvent]
    ) -> Sequence[Event]:
        return verify_idempotent_append(existing, drafts)

    async def get_event(self, session_id: str, event_id: str) -> Event | None:
        async with self._lock:
            self._ensure_active(session_id)
            event = self._event_ids[session_id].get(event_id)
            return upcast_event(event) if event is not None else None

    async def last_seq(self, session_id: str) -> int:
        async with self._lock:
            self._ensure_active(session_id)
            return len(self._events[session_id])
