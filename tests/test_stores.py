from __future__ import annotations

import asyncio
import json
import sqlite3

import httpx
import pytest
from helpers import CountingEventStore as CountingStore
from helpers import MinimalEventStore as MinimalStore
from helpers import closed_turn, request

from nextloop import (
    OpenAIProvider,
    SessionDeletedError,
    SQLiteOutbox,
    ToolCall,
    ToolRegistry,
    with_result_reads,
)
from nextloop.adapters.memory import InMemoryEventStore
from nextloop.adapters.observing import ObservingEventStore
from nextloop.adapters.sqlite import SQLiteEventStore
from nextloop.contracts import (
    EventType,
    InvariantViolation,
    NewEvent,
    SurfaceOp,
)
from nextloop.testing import (
    DuplicateEventIdStore,
    FaultInjectingEventStore,
    UncheckedWriterStore,
    WrongSurfaceStore,
    check_event_store,
)


@pytest.mark.asyncio
async def test_sqlite_reopen_preserves_surface_and_writer_fence(tmp_path):
    path = str(tmp_path / "events.sqlite3")
    store = SQLiteEventStore(path)
    epoch, seq, turn = await store.attach_writer("s")
    assert (epoch, seq, turn) == (1, 0, 0)
    drafts = [
        NewEvent(EventType.TURN_START, turn=1, step=0),
        NewEvent(
            EventType.USER_MESSAGE,
            turn=1,
            step=1,
            surface_op=SurfaceOp.APPEND,
            payload={"message": {"role": "user", "content": "before"}},
        ),
        NewEvent(
            EventType.COMPACTION,
            turn=1,
            step=1,
            surface_op=SurfaceOp.EPOCH,
            payload={"summary": "short"},
        ),
        NewEvent(
            EventType.USER_MESSAGE,
            turn=1,
            step=2,
            surface_op=SurfaceOp.APPEND,
            payload={"message": {"role": "user", "content": "after"}},
        ),
    ]
    await store.append("s", epoch, 1, drafts)
    surface = await store.load_surface("s")
    assert [
        event.payload.get(
            "summary", event.payload.get("message", {}).get("content")
        )
        for event in surface
    ] == [
        "short",
        "after",
    ]
    store.close()

    reopened = SQLiteEventStore(path)
    epoch2, seq2, turn2 = await reopened.attach_writer("s")
    assert (epoch2, seq2, turn2) == (2, 4, 1)
    with pytest.raises(InvariantViolation):
        await reopened.append(
            "s", epoch, seq2 + 1, [NewEvent(EventType.STEP_END, turn=1, step=1)]
        )
    assert len(await reopened.load_recovery("s")) == 4
    reopened.close()


@pytest.mark.asyncio
async def test_sqlite_idempotent_commit(tmp_path):
    store = SQLiteEventStore(str(tmp_path / "events.sqlite3"))
    epoch, _, _ = await store.attach_writer("s")
    draft = NewEvent(EventType.TURN_START, turn=1, step=0)
    first = await store.append("s", epoch, 1, [draft])
    second = await store.append("s", epoch, 1, [draft])
    assert first[0].event_id == second[0].event_id
    assert len(await store.load_recovery("s")) == 1
    store.close()


@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path):
    if request.param == "memory":
        yield InMemoryEventStore()
        return
    value = SQLiteEventStore(str(tmp_path / "contract.sqlite3"))
    yield value
    value.close()


@pytest.mark.asyncio
async def test_public_store_contract(store):
    corrupt_schema = None
    if isinstance(store, SQLiteEventStore):
        session_ids = []

        def corrupt_schema(session_id):
            session_ids.append(session_id)
            store._connection.execute(
                "UPDATE session_events SET schema_version = 'future' WHERE session_id = ?",
                (session_id,),
            )

        await check_event_store(store, corrupt_schema=corrupt_schema)
        assert session_ids
    else:
        await check_event_store(store)


class Unserializable:
    def __deepcopy__(self, memo):
        raise ValueError("cannot copy")


@pytest.mark.asyncio
async def test_failed_batch_is_atomic(store):
    epoch, _, _ = await store.attach_writer("s")
    drafts = [
        NewEvent(EventType.TURN_START, turn=1, step=0),
        NewEvent(
            EventType.STEP_START,
            turn=1,
            step=1,
            payload={"bad": Unserializable()},
        ),
    ]
    with pytest.raises((TypeError, ValueError)):
        await store.append("s", epoch, 1, drafts)
    assert await store.load_recovery("s") == ()


@pytest.mark.asyncio
async def test_sqlite_rejects_unknown_event_schema(tmp_path):
    store = SQLiteEventStore(str(tmp_path / "schema.sqlite3"))
    epoch, _, _ = await store.attach_writer("s")
    await store.append(
        "s", epoch, 1, [NewEvent(EventType.TURN_START, turn=1, step=0)]
    )
    store._connection.execute(
        "UPDATE session_events SET schema_version = 'future'"
    )

    with pytest.raises(InvariantViolation, match="future"):
        await store.load_recovery("s")
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "broken_store",
    [UncheckedWriterStore(), DuplicateEventIdStore(), WrongSurfaceStore()],
)
async def test_public_store_contract_rejects_known_bad_implementations(
    broken_store,
):
    with pytest.raises(AssertionError):
        await check_event_store(broken_store)


@pytest.mark.asyncio
async def test_delete_waits_for_short_external_write_lock(tmp_path):
    path = str(tmp_path / "delete-lock.sqlite3")
    store = SQLiteEventStore(path)
    holder = sqlite3.connect(path)
    holder.execute("BEGIN IMMEDIATE")
    deleting = asyncio.create_task(store.delete_session("s"))

    await asyncio.sleep(0.05)
    assert not deleting.done()
    holder.execute("ROLLBACK")
    await deleting

    holder.close()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["get_event", "last_seq"])
async def test_point_reads_keep_snapshot_during_delete(tmp_path, operation):
    path = str(tmp_path / f"{operation}-snapshot.sqlite3")
    store = SQLiteEventStore(path)
    other = SQLiteEventStore(path)
    for index in range(200):
        # bits:allow(BCS007): Python has no brace blocks
        session_id = f"s{index}"
        epoch, _, _ = await store.attach_writer(session_id)
        committed = await store.append(
            session_id,
            epoch,
            1,
            [NewEvent(EventType.TURN_START, turn=1, step=0)],
        )
        arguments = (committed[0].event_id,) if operation == "get_event" else ()
        reading = asyncio.create_task(
            getattr(store, operation)(session_id, *arguments)
        )
        deleting = asyncio.create_task(other.delete_session(session_id))
        try:
            result = await reading
        except SessionDeletedError:
            result = None
        else:
            if operation == "get_event":
                assert result is not None
                assert result.event_id == committed[0].event_id
            else:
                assert result == 1
        await deleting
    store.close()
    other.close()


@pytest.mark.asyncio
async def test_large_append_does_not_delay_independent_heartbeat(tmp_path):
    store = SQLiteEventStore(str(tmp_path / "large-append.sqlite3"))
    epoch, _, _ = await store.attach_writer("s")
    events = [
        NewEvent(
            EventType.USER_MESSAGE,
            turn=1,
            step=1,
            payload={"message": {"role": "user", "content": "x" * 4096}},
        )
        for _ in range(5000)
    ]
    appending = asyncio.create_task(store.append("s", epoch, 1, events))

    await asyncio.wait_for(asyncio.sleep(0.01), timeout=0.1)
    await appending

    store.close()


async def committed_result(store, content="hello"):
    epoch, _, _ = await store.attach_writer("s")
    event = NewEvent(
        EventType.TOOL_RESULT,
        turn=1,
        step=1,
        surface_op=SurfaceOp.APPEND,
        payload={"outcome": {"kind": "completed", "content": content}},
    )
    committed = await store.append("s", epoch, 1, [event])
    return committed[0]


async def read_page(store, event):
    runtime = with_result_reads(ToolRegistry(), store)
    arguments = {"event_id": event.event_id, "offset": 0, "limit": 256}
    return await runtime.execute(
        ToolCall("read", "read_tool_result", json.dumps(arguments)),
        arguments,
        session_id="s",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )


@pytest.mark.asyncio
async def test_result_read_uses_point_query_without_recovery_scan():
    store = CountingStore()
    event = await committed_result(store)
    reads = store.recovery_reads

    response = await read_page(store, event)

    assert "hello" in response.content
    assert store.recovery_reads == reads


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapper", ["observing", "fault", "none"])
async def test_missing_capabilities_fall_back_through_wrappers(wrapper):
    base = MinimalStore()
    if wrapper == "observing":
        store = ObservingEventStore(base, [])
    elif wrapper == "fault":
        store = FaultInjectingEventStore(base)
    else:
        store = base
    event = await committed_result(store)
    reads = base.recovery_reads

    response = await read_page(store, event)

    assert "hello" in response.content
    assert base.recovery_reads == reads + 1
    if wrapper == "observing":
        await store.close()


@pytest.mark.asyncio
async def test_idle_outbox_skips_recovery_read():
    store = CountingStore()
    epoch, _, _ = await store.attach_writer("s")
    await store.append("s", epoch, 1, closed_turn())
    outbox = SQLiteOutbox(store, ":memory:", [])
    await outbox.export_pending()
    reads = store.recovery_reads

    report = await outbox.export_pending()

    assert report.exported == 0
    assert store.recovery_reads == reads
    outbox.close()


@pytest.mark.asyncio
async def test_failed_sqlite_batch_is_atomic_and_preserves_error(tmp_path):
    store = SQLiteEventStore(str(tmp_path / "atomic.sqlite3"))
    epoch, _, _ = await store.attach_writer("s")

    with pytest.raises(TypeError):
        await store.append(
            "s",
            epoch,
            1,
            [
                NewEvent(EventType.TURN_START, turn=1, step=0),
                NewEvent(
                    EventType.STEP_START,
                    turn=1,
                    step=1,
                    payload={"bad": object()},
                ),
            ],
        )

    assert await store.load_recovery("s") == ()
    store.close()


@pytest.mark.asyncio
async def test_owned_openai_client_is_shared_and_closed_once(monkeypatch):
    chunk = {
        "choices": [{"delta": {"content": "done"}, "finish_reason": "stop"}]
    }
    body = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n"
    created = []
    real_client = httpx.AsyncClient

    def factory(**kwargs):
        kwargs["transport"] = httpx.MockTransport(
            lambda request: httpx.Response(200, text=body)
        )
        client = real_client(**kwargs)
        created.append(client)
        return client

    monkeypatch.setattr("nextloop.adapters.openai.httpx.AsyncClient", factory)
    provider = OpenAIProvider(
        model_id="test-model",
        base_url="https://provider.test/v1",
        api_key="secret",
    )

    await asyncio.gather(
        provider.complete(request(), attempt=1, cancel=asyncio.Event()),
        provider.complete(request(), attempt=1, cancel=asyncio.Event()),
    )
    assert len(created) == 1
    assert not created[0].is_closed

    await provider.close()
    await provider.close()

    assert created[0].is_closed


@pytest.mark.asyncio
async def test_external_client_remains_caller_owned():
    client = httpx.AsyncClient()
    provider = OpenAIProvider(
        model_id="test-model",
        base_url="https://provider.test/v1",
        api_key="secret",
        http_client=client,
    )

    await provider.close()

    assert not client.is_closed
    await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapper", ["observing", "fault"])
async def test_leased_wrappers_pass_store_conformance(wrapper):
    base = InMemoryEventStore(owner_id="owner", lease_seconds=10)
    store = (
        ObservingEventStore(base, [])
        if wrapper == "observing"
        else FaultInjectingEventStore(base)
    )

    await check_event_store(store)

    assert store.lease_seconds == base.lease_seconds
    if wrapper == "observing":
        await store.close()


@pytest.mark.asyncio
async def test_external_sqlite_write_lock_does_not_block_event_loop(tmp_path):
    path = str(tmp_path / "contended.sqlite3")
    holder = sqlite3.connect(path)
    contender = SQLiteEventStore(path)
    holder.execute("BEGIN IMMEDIATE")
    started = asyncio.get_running_loop().time()
    attaching = asyncio.create_task(contender.attach_writer("s"))

    await asyncio.sleep(0.05)
    elapsed = asyncio.get_running_loop().time() - started
    holder.execute("ROLLBACK")
    await attaching

    assert elapsed < 0.2
    holder.close()
    contender.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapper", ["observing", "fault"])
async def test_checked_attach_wrapper_rejection_does_not_advance_epoch(wrapper):
    base = InMemoryEventStore()
    store = (
        ObservingEventStore(base, [])
        if wrapper == "observing"
        else FaultInjectingEventStore(base)
    )

    def reject(history):
        raise InvariantViolation("not allowed")

    with pytest.raises(InvariantViolation, match="not allowed"):
        await store.attach_writer_checked("s", reject)
    epoch, last_seq, last_turn = await store.attach_writer("s")

    assert (epoch, last_seq, last_turn) == (1, 0, 0)
    if wrapper == "observing":
        await store.close()
