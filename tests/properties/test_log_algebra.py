from __future__ import annotations

import random
from collections.abc import Sequence

import pytest
from helpers import config

from nextloop import (
    Event,
    EventStore,
    EventType,
    InMemoryEventStore,
    InvariantViolation,
    Message,
    NewEvent,
    SQLiteEventStore,
    SurfaceOp,
)
from nextloop.events.codec import (
    fold_projection_facts,
    is_surface_event,
    message_to_data,
)
from nextloop.events.pending import completed_input_outcome, pending_inputs
from nextloop.events.project import (
    latest_working_context,
    make_working_context_message,
    project_events,
)


def _commit(
    seq: int,
    event_type: EventType,
    *,
    turn: int = 1,
    step: int = 0,
    surface_op: SurfaceOp = SurfaceOp.NONE,
    payload: dict | None = None,
) -> Event:
    return Event(
        session_id="s",
        seq=seq,
        turn=turn,
        step=step,
        attempt=0,
        writer_epoch=1,
        event_id=f"e{seq}",
        event_type=event_type,
        surface_op=surface_op,
        payload=payload or {},
        occurred_at="2026-01-01T00:00:00+00:00",
    )


def _random_log(rng: random.Random) -> list[Event]:
    events: list[Event] = []
    accepted: dict[str, str] = {}
    consumed: set[str] = set()
    working: tuple[str, Message] | None = None
    seq = 0
    for _ in range(rng.randint(8, 44)):
        seq += 1
        choice = rng.randrange(6)
        if choice in (0, 1) or not accepted:
            input_id = rng.choice(["a", "b", "c"])
            content = accepted.get(input_id) or rng.choice(["x", "yy", "zzz"])
            accepted[input_id] = content
            events.append(
                _commit(
                    seq,
                    EventType.INPUT_ACCEPTED,
                    payload={"input_id": input_id, "content": content},
                )
            )
        elif choice == 2:
            pending_ids = [k for k in accepted if k not in consumed]
            if not pending_ids:
                continue
            input_id = rng.choice(pending_ids)
            consumed.add(input_id)
            events.append(
                _commit(
                    seq,
                    EventType.USER_MESSAGE,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "input_id": input_id,
                        "message": message_to_data(
                            Message(role="user", content=accepted[input_id])
                        ),
                    },
                )
            )
        elif choice == 3:
            events.append(
                _commit(
                    seq,
                    EventType.COMPACTION,
                    surface_op=SurfaceOp.EPOCH,
                    payload={
                        "summary": f"summary-{seq}",
                        "source_seqs": [[1, seq - 1]],
                    },
                )
            )
            if working is not None:
                seq += 1
                action, message = working
                events.append(
                    _commit(
                        seq,
                        EventType.USER_MESSAGE,
                        surface_op=SurfaceOp.APPEND,
                        payload={
                            "working_context": {"action": action},
                            "message": message_to_data(message),
                        },
                    )
                )
        elif choice == 4:
            action = rng.choice(["set", "clear"])
            message = Message(role="user", content=f"ctx-{seq}")
            working = (action, message)
            events.append(
                _commit(
                    seq,
                    EventType.USER_MESSAGE,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "working_context": {"action": action},
                        "message": message_to_data(message),
                    },
                )
            )
        else:
            events.append(
                _commit(
                    seq,
                    EventType.TOOL_BATCH_REJECTED,
                    step=seq,
                    payload={"reason": "bad"},
                )
            )
    return events


@pytest.mark.parametrize("seed", range(40))
def test_pending_input_log_algebra_is_compaction_invariant(seed: int) -> None:
    events = _random_log(random.Random(seed))
    without_compactions = [
        e for e in events if e.event_type != EventType.COMPACTION
    ]
    assert pending_inputs(events) == pending_inputs(without_compactions)

    latest_accept: dict[str, Event] = {}
    consumed: set[str] = set()
    for event in events:
        if event.event_type == EventType.INPUT_ACCEPTED:
            input_id = str(event.payload["input_id"])
            latest_accept[input_id] = event
            consumed.discard(input_id)
        elif event.event_type == EventType.USER_MESSAGE and event.payload.get(
            "input_id"
        ):
            consumed.add(str(event.payload["input_id"]))
    expected_ids = [
        e.payload["input_id"]
        for e in sorted(latest_accept.values(), key=lambda e: e.seq)
        if e.payload["input_id"] not in consumed
    ]
    assert [item.input_id for item in pending_inputs(events)] == expected_ids


@pytest.mark.parametrize("seed", range(40))
def test_surface_watermark_matches_incremental_fold_and_working_context(
    seed: int,
) -> None:
    events = _random_log(random.Random(seed))
    epoch_seq = max(
        (e.seq for e in events if e.surface_op == SurfaceOp.EPOCH), default=1
    )
    surface = tuple(
        e
        for e in events
        if e.seq >= epoch_seq and is_surface_event(e.event_type, e.surface_op)
    )
    incremental: list[Event] = []
    for event in events:
        if event.surface_op == SurfaceOp.EPOCH:
            incremental = [event]
        elif is_surface_event(event.event_type, event.surface_op):
            incremental.append(event)
    assert tuple(incremental) == surface

    cfg = config(compaction_prompt="compact")
    surface_req = project_events(
        surface, session_id="s", turn=1, step=1, config=cfg, tools=()
    ).request
    resumed_surface = tuple(
        e
        for e in events
        if e.seq >= epoch_seq
        and (
            is_surface_event(e.event_type, e.surface_op)
            or e.event_type == EventType.INPUT_ACCEPTED
        )
    )
    assert (
        project_events(
            resumed_surface,
            session_id="s",
            turn=1,
            step=1,
            config=cfg,
            tools=(),
        ).request.canonical_bytes()
        == surface_req.canonical_bytes()
    )
    assert (
        latest_working_context(events)
        == fold_projection_facts(surface).working_context
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(12))
async def test_memory_and_sqlite_surface_parity_under_random_logs(
    seed: int, tmp_path
) -> None:
    events = _random_log(random.Random(seed))
    drafts = [
        NewEvent(
            e.event_type,
            turn=e.turn,
            step=e.step,
            surface_op=e.surface_op,
            payload=e.payload,
            event_id=e.event_id,
        )
        for e in events
    ]
    sqlite = SQLiteEventStore(tmp_path / "parity.db")
    stores: Sequence[EventStore] = (InMemoryEventStore(), sqlite)
    surfaces = []
    recoveries = []
    for store in stores:
        epoch, _, _ = await store.attach_writer("s")
        await store.append("s", epoch, 1, drafts)
        surfaces.append(await store.load_surface("s"))
        recoveries.append(await store.load_recovery("s"))
    sqlite.close()

    def shape(items):
        return [
            (e.seq, e.event_type, e.turn, e.step, e.surface_op, e.payload)
            for e in items
        ]

    assert shape(surfaces[0]) == shape(surfaces[1])
    assert shape(recoveries[0]) == shape(recoveries[1])


def test_conflicting_input_id_raises_even_after_compaction() -> None:
    events = [
        _commit(
            1,
            EventType.INPUT_ACCEPTED,
            payload={"input_id": "a", "content": "original"},
        ),
        _commit(
            2,
            EventType.COMPACTION,
            surface_op=SurfaceOp.EPOCH,
            payload={"summary": "s"},
        ),
    ]
    with pytest.raises(InvariantViolation):
        completed_input_outcome(events, "s", "a", "mutated")


def test_completed_input_outcome_ignores_unrelated_pending_ids() -> None:
    events = [
        _commit(
            1,
            EventType.INPUT_ACCEPTED,
            payload={"input_id": "done", "content": "x"},
        ),
        _commit(2, EventType.TURN_START, turn=1),
        _commit(
            3,
            EventType.USER_MESSAGE,
            turn=1,
            step=1,
            surface_op=SurfaceOp.APPEND,
            payload={
                "input_id": "done",
                "message": message_to_data(Message(role="user", content="x")),
            },
        ),
        _commit(
            4,
            EventType.TURN_END,
            turn=1,
            step=1,
            payload={"status": "succeeded", "final_message_id": "f1"},
        ),
        _commit(
            5,
            EventType.INPUT_ACCEPTED,
            turn=2,
            payload={"input_id": "p", "content": "y"},
        ),
    ]
    outcome = completed_input_outcome(events, "s", "done", "x")
    assert outcome is not None
    assert outcome.status == "succeeded"
    assert outcome.final_message_id == "f1"
    assert [p.input_id for p in pending_inputs(events)] == ["p"]


def test_working_context_helpers_roundtrip() -> None:
    message = make_working_context_message("remember this")
    assert message.role == "user"
    assert "remember this" in message.content
