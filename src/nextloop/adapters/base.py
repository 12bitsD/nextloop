from __future__ import annotations

from collections.abc import Sequence
from typing import cast

from ..contracts import Event, EventStore, NewEvent
from .capabilities import (
    HistoryCheck,
    read_event,
    read_last_seq,
    uses_last_seq_fallback,
)


class EventStoreWrapper:
    def __init__(self, store: EventStore) -> None:
        self._store = store

    @property
    def lease_seconds(self) -> float | None:
        return getattr(self._store, "lease_seconds", None)

    @property
    def last_seq_fallback(self) -> bool:
        return uses_last_seq_fallback(self._store)

    async def session_ids(self) -> Sequence[str]:
        return await self._store.session_ids()

    async def delete_session(self, session_id: str) -> None:
        await self._store.delete_session(session_id)

    async def attach_writer(
        self,
        session_id: str,
        *,
        force: bool = False,  # bits:allow(BCS004): established API
    ) -> tuple[int, int, int]:
        return await self._store.attach_writer(session_id, force=force)

    async def attach_writer_checked(
        self,
        session_id: str,
        check: HistoryCheck,
        *,
        # bits:allow(BCS004): established API/test-double signature
        force: bool = False,
        initial_events: Sequence[NewEvent] = (),
    ) -> tuple[int, int, int, Sequence[Event]]:
        checked = getattr(self._store, "attach_writer_checked", None)
        if callable(checked):
            return cast(
                "tuple[int, int, int, Sequence[Event]]",
                await checked(
                    session_id,
                    check,
                    force=force,
                    initial_events=initial_events,
                ),
            )
        history = await self.load_recovery(session_id)
        check(history)
        epoch, last_seq, last_turn = await self.attach_writer(
            session_id, force=force
        )
        if initial_events:
            committed = await self.append(
                session_id, epoch, last_seq + 1, initial_events
            )
            last_seq, last_turn = committed[-1].seq, committed[-1].turn
        return epoch, last_seq, last_turn, history

    async def check_writer(self, session_id: str, writer_epoch: int) -> None:
        await self._store.check_writer(session_id, writer_epoch)

    async def renew_writer(self, session_id: str, writer_epoch: int) -> None:
        await self._store.renew_writer(session_id, writer_epoch)

    async def has_writer(self, session_id: str) -> bool:
        return await self._store.has_writer(session_id)

    async def append(
        self,
        session_id: str,
        writer_epoch: int,
        expected_seq: int,
        events: Sequence[NewEvent],
    ) -> Sequence[Event]:
        return await self._store.append(
            session_id, writer_epoch, expected_seq, events
        )

    async def load_surface(self, session_id: str) -> Sequence[Event]:
        return await self._store.load_surface(session_id)

    async def load_recovery(self, session_id: str) -> Sequence[Event]:
        return await self._store.load_recovery(session_id)

    async def get_event(self, session_id: str, event_id: str) -> Event | None:
        return await read_event(
            self._store, session_id, event_id, load_recovery=self.load_recovery
        )

    async def last_seq(self, session_id: str) -> int:
        return await read_last_seq(self._store, session_id)

    async def close(self) -> None:
        close = getattr(self._store, "close", None)
        if callable(close):
            result = close()
            if hasattr(result, "__await__"):
                await result
