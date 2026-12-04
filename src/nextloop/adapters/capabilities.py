from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import cast

from ..contracts import Event, EventStore, NewEvent
from ..events.summary import SessionAttach

HistoryCheck = Callable[[Sequence[Event]], None]


async def read_event(
    store: EventStore,
    session_id: str,
    event_id: str,
    *,
    load_recovery: Callable[[str], Awaitable[Sequence[Event]]] | None = None,
) -> Event | None:
    get_event = getattr(store, "get_event", None)
    if callable(get_event):
        return cast(Event | None, await get_event(session_id, event_id))
    loader = store.load_recovery if load_recovery is None else load_recovery
    events = await loader(session_id)
    return next((event for event in events if event.event_id == event_id), None)


async def read_last_seq(store: EventStore, session_id: str) -> int:
    last_seq = getattr(store, "last_seq", None)
    if callable(last_seq):
        return cast(int, await last_seq(session_id))
    events = await store.load_recovery(session_id)
    return events[-1].seq if events else 0


def uses_last_seq_fallback(store: EventStore) -> bool:
    return not callable(getattr(store, "last_seq", None)) or bool(
        getattr(store, "last_seq_fallback", False)
    )


def supports_session_attach(store: EventStore) -> bool:
    return callable(getattr(store, "attach_session_writer", None))


async def attach_session_writer(
    store: EventStore, session_id: str, *, input_id: str, content: str
) -> SessionAttach | None:
    attach = getattr(store, "attach_session_writer", None)
    if not callable(attach):
        return None
    return cast(
        SessionAttach | None,
        await attach(session_id, input_id=input_id, content=content),
    )


async def attach_writer_with_check(
    store: EventStore,
    session_id: str,
    check: HistoryCheck,
    *,
    # bits:allow(BCS004): established API/test-double signature
    force: bool = False,
    initial_events: Sequence[NewEvent] = (),
) -> tuple[int, int, int, Sequence[Event]]:
    checked_attach = getattr(store, "attach_writer_checked", None)
    if callable(checked_attach):
        return cast(
            tuple[int, int, int, Sequence[Event]],
            await checked_attach(
                session_id, check, force=force, initial_events=initial_events
            ),
        )
    history = await store.load_recovery(session_id)
    check(history)
    epoch, last_seq, last_turn = await store.attach_writer(
        session_id, force=force
    )
    if initial_events:
        committed = await store.append(
            session_id, epoch, last_seq + 1, initial_events
        )
        last_seq, last_turn = committed[-1].seq, committed[-1].turn
    return epoch, last_seq, last_turn, history
