"""SQLite summary cache: incremental summary, write-amp reduction, self-heal."""

from __future__ import annotations

import json
import sqlite3

import pytest

from nextloop.adapters.sqlite import SQLiteEventStore
from nextloop.contracts import (
    Event,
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


def _event(draft: NewEvent, seq: int) -> Event:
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


def _external_rewrite(path: str, session_id: str, events) -> None:
    """Simulate Nika's rewind: replace history and refresh summary_json."""
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "DELETE FROM session_events WHERE session_id = ?", (session_id,)
        )
        for event in events:
            conn.execute(
                "INSERT INTO session_events("
                "session_id, seq, turn, step, attempt, writer_epoch, "
                "event_id, event_type, surface_op, payload_json, "
                "occurred_at, schema_version) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    event.seq,
                    event.turn,
                    event.step,
                    event.attempt,
                    event.writer_epoch,
                    event.event_id,
                    event.event_type.value,
                    event.surface_op.value,
                    json.dumps(event.payload),
                    event.occurred_at,
                    event.schema_version,
                ),
            )
        summary = SessionSummary.from_events(session_id, list(events))
        conn.execute(
            "INSERT INTO session_meta(session_id, summary_json) VALUES (?, ?) "
            "ON CONFLICT(session_id) DO UPDATE "
            "SET summary_json = excluded.summary_json",
            (session_id, json.dumps(summary.to_dict())),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_hot_store_sees_external_rewind_truncation(tmp_path):
    path = str(tmp_path / "events.sqlite3")
    store = SQLiteEventStore(path)
    try:
        attached = await store.attach_session_writer(
            "s", input_id="in-1", content="hello"
        )
        assert attached is not None
        await _complete_turn(
            store, "s", attached.epoch, attached.last_seq, turn=1
        )
        second = await store.attach_session_writer(
            "s", input_id="in-2", content="next"
        )
        assert second is not None
        await _complete_turn(store, "s", second.epoch, second.last_seq, turn=2)
        third = await store.attach_session_writer(
            "s", input_id="in-3", content="third"
        )
        assert third is not None
        await store.append(
            "s", third.epoch, third.last_seq + 1, _neutral_drafts(turn=3)
        )
        events = await store.load_recovery("s")
        assert store._summary_cache  # hot cache populated
        # Another connection rewinds to the end of turn 1 (Nika rewind_ops).
        cutoff = next(
            ev.seq
            for ev in events
            if ev.event_type == EventType.TURN_END and ev.turn == 1
        )
        _external_rewrite(path, "s", events[:cutoff])
        truncated = SessionSummary.from_events("s", events[:cutoff])
        state = await store.load_session_state("s")
        assert state is not None
        assert state[0].to_dict() == truncated.to_dict()
        assert state[0].open_turns == set()
        # Attaching after the rewind continues from the truncated fold.
        reattached = await store.attach_session_writer(
            "s", input_id="in-after", content="after rewind"
        )
        assert reattached is not None
        assert reattached.last_turn == truncated.last_turn + 1
    finally:
        store.close()


@pytest.mark.asyncio
async def test_hot_store_sees_rewind_then_new_events_same_max_seq(tmp_path):
    path = str(tmp_path / "events.sqlite3")
    store = SQLiteEventStore(path)
    try:
        attached = await store.attach_session_writer(
            "s", input_id="in-1", content="hello"
        )
        assert attached is not None
        await _complete_turn(
            store, "s", attached.epoch, attached.last_seq, turn=1
        )
        second = await store.attach_session_writer(
            "s", input_id="in-2", content="next"
        )
        assert second is not None
        max_seq = await _complete_turn(
            store, "s", second.epoch, second.last_seq, turn=2
        )
        events = list(await store.load_recovery("s"))
        # Truncate to turn 1 and append different events up to the same
        # max_seq from an external connection, refreshing summary_json.
        cutoff = next(
            ev.seq
            for ev in events
            if ev.event_type == EventType.TURN_END and ev.turn == 1
        )
        keep = events[:cutoff]
        rewritten = list(keep)
        tail_count = max_seq - cutoff
        for offset in range(1, tail_count + 1):
            rewritten.append(
                Event(
                    session_id="s",
                    seq=cutoff + offset,
                    turn=2,
                    step=0,
                    attempt=0,
                    writer_epoch=1,
                    event_id=f"external-{offset}",
                    event_type=(
                        EventType.INPUT_ACCEPTED
                        if offset == 1
                        else EventType.TURN_START
                    ),
                    surface_op=SurfaceOp.NONE,
                    payload=(
                        {"input_id": "in-ext", "content": "external"}
                        if offset == 1
                        else {}
                    ),
                    occurred_at="2026-01-01T00:00:00+00:00",
                )
            )
        _external_rewrite(path, "s", rewritten)
        expected = SessionSummary.from_events("s", rewritten)
        assert expected.last_seq == max_seq
        assert expected.open_turns == {2}
        # Hot cache has the same last_seq but a different tail event_id.
        attach = await store.attach_session_writer(
            "s", input_id="in-3", content="x"
        )
        # Turn 2 is open in the rewritten history -> attach returns None.
        assert attach is None
        await store.append(
            "s",
            second.epoch,
            max_seq + 1,
            [_turn_end(2, "fm-ext")],
        )
        state = await store.load_session_state("s")
        assert state is not None
        expected_after = SessionSummary.from_events(
            "s", await store.load_recovery("s")
        )
        assert state[0].to_dict() == expected_after.to_dict()
        assert "in-ext" in state[0].accepted_inputs
        assert "in-2" not in state[0].accepted_inputs
    finally:
        store.close()


@pytest.mark.asyncio
async def test_cross_store_delete_and_reuse_invalidates_cache(tmp_path):
    path = str(tmp_path / "events.sqlite3")
    store_a = SQLiteEventStore(path)
    store_b = SQLiteEventStore(path)
    try:
        attached = await store_a.attach_session_writer(
            "s", input_id="in-1", content="hello"
        )
        assert attached is not None
        await _complete_turn(
            store_a, "s", attached.epoch, attached.last_seq, turn=1
        )
        state = await store_a.load_session_state("s")
        assert state is not None and state[0].accepted_inputs

        # Store B attaches the next turn; store A's hot cache is now behind.
        second = await store_b.attach_session_writer(
            "s", input_id="in-2", content="two"
        )
        assert second is not None
        await _complete_turn(
            store_b, "s", second.epoch, second.last_seq, turn=2
        )
        third = await store_a.attach_session_writer(
            "s", input_id="in-3", content="three"
        )
        assert third is not None
        assert third.last_turn == 3
        await _complete_turn(store_a, "s", third.epoch, third.last_seq, turn=3)
        full = SessionSummary.from_events("s", await store_a.load_recovery("s"))
        for store in (store_a, store_b):
            loaded = await store.load_session_state("s")
            assert loaded is not None
            assert loaded[0].to_dict() == full.to_dict()

        # Store B deletes the session; A must not serve the old cached summary.
        await store_b.delete_session("s")
        with pytest.raises(SessionDeletedError):
            await store_a.load_session_state("s")
        with pytest.raises(SessionDeletedError):
            await store_a.attach_session_writer(
                "s", input_id="in-4", content="four"
            )
        # A purge drops the tombstone and the id is reused from scratch.
        _sql(
            path, "DELETE FROM session_tombstones WHERE session_id = ?", ("s",)
        )
        fresh = await store_a.attach_session_writer(
            "s", input_id="in-new", content="fresh"
        )
        assert fresh is not None
        assert fresh.last_turn == 1
        assert fresh.summary is not None
        assert fresh.summary.last_seq == 0
        assert fresh.summary.accepted_inputs == {}
    finally:
        store_a.close()
        store_b.close()


@pytest.mark.asyncio
async def test_summary_meta_ahead_of_log_is_rebuilt(tmp_path):
    path = str(tmp_path / "events.sqlite3")
    store = SQLiteEventStore(path)
    attached = await store.attach_session_writer(
        "s", input_id="in-1", content="hello"
    )
    assert attached is not None
    await _complete_turn(store, "s", attached.epoch, attached.last_seq, turn=1)
    events = await store.load_recovery("s")
    expected = SessionSummary.from_events("s", events).to_dict()
    # Persist a summary that claims more progress than the event log has.
    ahead = SessionSummary.from_events("s", events)
    ahead.last_seq = events[-1].seq + 5
    ahead.open_turns.add(9)
    _sql(
        path,
        "UPDATE session_meta SET summary_json = ? WHERE session_id = ?",
        (json.dumps(ahead.to_dict()), "s"),
    )
    store.close()

    fresh = SQLiteEventStore(path)
    try:
        state = await fresh.load_session_state("s")
        assert state is not None
        assert state[0].to_dict() == expected
    finally:
        fresh.close()


def test_summary_feed_flags_approval_lock_and_delivery_changes():
    summary = SessionSummary("s")
    lock = NewEvent(
        EventType.TOOL_RESULT,
        turn=1,
        step=1,
        payload={
            "call_id": "c1",
            "operation_id": "op-1",
            "outcome": {"kind": "uncertain_hanging", "resource_locks": ["r1"]},
        },
    )
    assert summary.feed([_event(lock, 1)]) is True
    assert summary.resource_locks() == frozenset({"r1"})
    assert summary.feed([_event(lock, 2)]) is False
    second_lock = NewEvent(
        EventType.TOOL_RESULT,
        turn=1,
        step=2,
        payload={
            "call_id": "c2",
            "operation_id": "op-2",
            "outcome": {"kind": "uncertain_hanging", "resource_locks": ["r1"]},
        },
    )
    assert summary.feed([_event(second_lock, 3)]) is True
    release = NewEvent(
        EventType.TOOL_RESULT,
        turn=1,
        step=3,
        payload={
            "call_id": "c1",
            "operation_id": "op-1",
            "outcome": {"kind": "completed", "release_resources": ["r1"]},
        },
    )
    assert summary.feed([_event(release, 4)]) is True
    # Releasing an already-released holder changes nothing, even though the
    # resource lock is still held by another operation.
    assert summary.feed([_event(release, 5)]) is False
    assert summary.resource_locks() == frozenset({"r1"})

    approval = NewEvent(
        EventType.APPROVAL_REQUESTED,
        turn=1,
        step=3,
        payload={
            "approval_id": "ap-1",
            "origin_turn": 1,
            "origin_step": 3,
            "items": [
                {
                    "operation_id": "op-2",
                    "call_id": "c2",
                    "name": "danger",
                    "arguments": "{}",
                    "policy_version": "1",
                }
            ],
        },
    )
    assert summary.feed([_event(approval, 6)]) is True
    assert summary.approval is not None
    assert summary.feed([_event(approval, 7)]) is False
    completed = NewEvent(
        EventType.TOOL_RESULT,
        turn=1,
        step=4,
        payload={"call_id": "c2", "operation_id": "op-2", "outcome": {}},
    )
    assert summary.feed([_event(completed, 8)]) is True
    assert summary.approval is None

    final = NewEvent(
        EventType.FINAL_MESSAGE,
        turn=1,
        step=5,
        surface_op=SurfaceOp.APPEND,
        payload={"final_message_id": "fm-1", "content": "done"},
    )
    assert summary.feed([_event(final, 9)]) is True
    assert summary.feed([_event(final, 10)]) is False
    unknown = NewEvent(
        EventType.DELIVERY_UNKNOWN,
        turn=1,
        step=5,
        payload={"final_message_id": "fm-1", "error": "timeout"},
    )
    assert summary.feed([_event(unknown, 11)]) is True
    assert summary.feed([_event(unknown, 12)]) is False
    committed = NewEvent(
        EventType.DELIVERY_COMMITTED,
        turn=1,
        step=5,
        payload={"final_message_id": "fm-1"},
    )
    assert summary.feed([_event(committed, 13)]) is True
    assert summary.feed([_event(committed, 14)]) is False
