"""SQLite summary cache: incremental summary, write-amp reduction, self-heal."""

from __future__ import annotations

import json
import sqlite3

import pytest

from nextloop.adapters.sqlite import SQLiteEventStore
from nextloop.contracts import (
    EventType,
    NewEvent,
    SessionDeletedError,
    SurfaceOp,
)
from nextloop.events.summary import SessionSummary


def _summary_json(path: str, session_id: str) -> str | None:
    conn = sqlite3.connect(path)
    try:
        row = conn.execute(
            "SELECT summary_json FROM session_meta WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return None if row is None else str(row[0])
    finally:
        conn.close()


def _sql(path: str, statement: str, params: tuple[object, ...] = ()) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(statement, params)
        conn.commit()
    finally:
        conn.close()


def _neutral_drafts(turn: int) -> list[NewEvent]:
    """High-frequency events that must not change the persisted summary."""
    return [
        NewEvent(EventType.STEP_START, turn=turn, step=1),
        NewEvent(
            EventType.ASSISTANT_MESSAGE,
            turn=turn,
            step=1,
            surface_op=SurfaceOp.APPEND,
            payload={
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "thinking",
                    "tool_calls": [
                        {
                            "call_id": "call-1",
                            "name": "noop",
                            "arguments": "{}",
                            "operation_id": "op-1",
                        }
                    ],
                },
            },
        ),
        NewEvent(
            EventType.TOOL_CALL,
            turn=turn,
            step=1,
            payload={
                "call_id": "call-1",
                "name": "noop",
                "arguments": "{}",
                "operation_id": "op-1",
                "resources": [],
            },
        ),
        NewEvent(
            EventType.TOOL_RESULT,
            turn=turn,
            step=1,
            payload={
                "call_id": "call-1",
                "operation_id": "op-1",
                "outcome": {
                    "kind": "completed",
                    "release_resources": [],
                },
            },
        ),
        NewEvent(EventType.STEP_END, turn=turn, step=1),
    ]


def _turn_end(turn: int, final_message_id: str | None = None) -> NewEvent:
    payload: dict[str, object] = {"status": "succeeded"}
    if final_message_id is not None:
        payload["final_message_id"] = final_message_id
    return NewEvent(EventType.TURN_END, turn=turn, step=1, payload=payload)


async def _complete_turn(
    store: SQLiteEventStore, session_id: str, epoch: int, seq: int, turn: int
) -> int:
    committed = await store.append(
        session_id,
        epoch,
        seq + 1,
        [
            *_neutral_drafts(turn),
            NewEvent(
                EventType.FINAL_MESSAGE,
                turn=turn,
                step=1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "final_message_id": f"fm-{turn}",
                    "content": f"answer {turn}",
                },
            ),
            _turn_end(turn, f"fm-{turn}"),
        ],
    )
    return int(committed[-1].seq)


@pytest.mark.asyncio
async def test_summary_feed_reports_only_substantive_state_changes():
    summary = SessionSummary("s")
    events = []
    for index, draft in enumerate(_neutral_drafts(1), start=1):
        events.append(_event(draft, index))
    assert summary.feed(events) is False
    assert (summary.last_seq, summary.last_turn) == (5, 1)

    started = [
        _event(
            NewEvent(EventType.TURN_START, turn=2, step=0),
            6,
        ),
        _event(
            NewEvent(
                EventType.INPUT_ACCEPTED,
                turn=2,
                step=0,
                payload={"input_id": "in-2", "content": "go"},
            ),
            7,
        ),
    ]
    assert summary.feed(started) is True
    assert summary.open_turns == {2}
    ended = [_event(_turn_end(2, "fm-2"), 8)]
    assert summary.feed(ended) is True
    assert summary.open_turns == set()
    # A batch whose only effect is seq/turn advancement changes nothing.
    assert summary.feed([_event(_neutral_drafts(2)[0], 9)]) is False


def _event(draft: NewEvent, seq: int):
    from nextloop.contracts import Event

    return Event(
        session_id="s",
        seq=seq,
        turn=draft.turn,
        step=draft.step,
        attempt=draft.attempt,
        writer_epoch=1,
        event_id=f"e{seq}",
        event_type=draft.event_type,
        surface_op=draft.surface_op,
        payload=dict(draft.payload),
        occurred_at="2026-01-01T00:00:00+00:00",
    )


@pytest.mark.asyncio
async def test_sqlite_skips_summary_rewrite_for_neutral_events(tmp_path):
    path = str(tmp_path / "events.sqlite3")
    store = SQLiteEventStore(path)
    attached = await store.attach_session_writer(
        "s", input_id="in-1", content="hello"
    )
    assert attached is not None
    assert attached.summary is not None
    snapshot = attached.summary.to_dict()
    baseline = _summary_json(path, "s")
    assert baseline is not None
    assert json.loads(baseline)["open_turns"] == [1]

    committed = await store.append(
        "s", attached.epoch, attached.last_seq + 1, _neutral_drafts(1)
    )
    assert len(committed) == 5
    assert _summary_json(path, "s") == baseline, (
        "summary-neutral events must not rewrite summary_json"
    )
    # The attach snapshot must not be mutated by later appends.
    assert attached.summary.to_dict() == snapshot
    store.close()

    reopened = SQLiteEventStore(path)
    try:
        tail = await reopened.append(
            "s",
            attached.epoch,
            committed[-1].seq + 1,
            [_turn_end(1, "fm-1")],
        )
        assert tail[-1].seq == committed[-1].seq + 1
        persisted = _summary_json(path, "s")
        assert persisted is not None
        assert json.loads(persisted)["open_turns"] == []
        state = await reopened.load_session_state("s")
        assert state is not None
        events = await reopened.load_recovery("s")
        full = SessionSummary.from_events("s", events)
        assert state[0].to_dict() == full.to_dict()
        assert full.last_seq == committed[-1].seq + 1
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_sqlite_returned_summary_snapshots_are_independent(tmp_path):
    path = str(tmp_path / "events.sqlite3")
    store = SQLiteEventStore(path)
    try:
        attached = await store.attach_session_writer(
            "s", input_id="in-1", content="hello"
        )
        assert attached is not None and attached.summary is not None
        before = attached.summary.to_dict()
        await store.append(
            "s",
            attached.epoch,
            attached.last_seq + 1,
            [
                *_neutral_drafts(1),
                _turn_end(1, "fm-1"),
            ],
        )
        assert attached.summary.to_dict() == before
        state = await store.load_session_state("s")
        assert state is not None
        loaded = state[0].to_dict()
        # A follow-up turn feeds the cached summary; the returned state object
        # must not change under the caller.
        second = await store.attach_session_writer(
            "s", input_id="in-2", content="next"
        )
        assert second is not None
        assert state[0].to_dict() == loaded
        assert "in-2" not in state[0].accepted_inputs
    finally:
        store.close()


@pytest.mark.asyncio
async def test_sqlite_self_heals_missing_corrupt_and_stale_summary_meta(
    tmp_path,
):
    path = str(tmp_path / "events.sqlite3")
    store = SQLiteEventStore(path)
    attached = await store.attach_session_writer(
        "s", input_id="in-1", content="first"
    )
    assert attached is not None
    seq = await _complete_turn(
        store, "s", attached.epoch, attached.last_seq, turn=1
    )
    stale_json = _summary_json(path, "s")
    assert stale_json is not None

    second = await store.attach_session_writer(
        "s", input_id="in-2", content="second"
    )
    assert second is not None
    seq = await _complete_turn(
        store, "s", second.epoch, second.last_seq, turn=2
    )
    tail_end = await store.append(
        "s",
        second.epoch,
        seq + 1,
        [
            NewEvent(EventType.TURN_START, turn=3, step=0),
            _turn_end(3, None),
        ],
    )
    assert tail_end[-1].seq == seq + 2
    events = await store.load_recovery("s")
    expected = SessionSummary.from_events("s", events).to_dict()
    store.close()

    for label, mutate in (
        (
            "missing",
            lambda: _sql(
                path, "DELETE FROM session_meta WHERE session_id = ?", ("s",)
            ),
        ),
        (
            "corrupt",
            lambda: _sql(
                path,
                "UPDATE session_meta SET summary_json = ? WHERE session_id = ?",
                ("{not json", "s"),
            ),
        ),
        (
            "stale",
            lambda: _sql(
                path,
                "UPDATE session_meta SET summary_json = ? WHERE session_id = ?",
                (stale_json, "s"),
            ),
        ),
    ):
        mutate()
        fresh = SQLiteEventStore(path)
        try:
            state = await fresh.load_session_state("s")
            assert state is not None, label
            assert state[0].to_dict() == expected, label
        finally:
            fresh.close()


@pytest.mark.asyncio
async def test_delete_session_clears_cached_summary(tmp_path):
    path = str(tmp_path / "events.sqlite3")
    store = SQLiteEventStore(path)
    attached = await store.attach_session_writer(
        "s", input_id="in-1", content="hello"
    )
    assert attached is not None
    await _complete_turn(store, "s", attached.epoch, attached.last_seq, turn=1)
    await store.delete_session("s")
    with pytest.raises(SessionDeletedError):
        await store.attach_session_writer("s", input_id="in-2", content="x")
    # Simulate a purge that dropped the tombstone; a reused session id must
    # not resurrect the deleted session's cached summary.
    _sql(path, "DELETE FROM session_tombstones WHERE session_id = ?", ("s",))
    fresh = await store.attach_session_writer(
        "s", input_id="in-2", content="again"
    )
    assert fresh is not None
    assert fresh.last_turn == 1
    assert fresh.summary is not None
    assert fresh.summary.accepted_inputs == {}
    assert fresh.summary.last_seq == 0
    store.close()


@pytest.mark.asyncio
async def test_sqlite_synchronous_option(tmp_path):
    default_store = SQLiteEventStore(str(tmp_path / "default.db"))
    try:
        mode = default_store._connection.execute(
            "PRAGMA synchronous"
        ).fetchone()
        assert mode is not None and int(mode[0]) == 2  # FULL
    finally:
        default_store.close()

    normal = SQLiteEventStore(str(tmp_path / "normal.db"), synchronous="normal")
    try:
        mode = normal._connection.execute("PRAGMA synchronous").fetchone()
        assert mode is not None and int(mode[0]) == 1  # NORMAL
        epoch, seq, _ = await normal.attach_writer("s")
        saved = await normal.append("s", epoch, seq + 1, _neutral_drafts(1))
        assert len(saved) == 5
    finally:
        normal.close()

    with pytest.raises(ValueError):
        SQLiteEventStore(str(tmp_path / "bad.db"), synchronous="OFF")
