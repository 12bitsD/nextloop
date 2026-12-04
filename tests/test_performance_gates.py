from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
from helpers import FakeDelivery, FakeProvider, call, config, context, registry

from nextloop import (
    AgentLoop,
    CandidateRequest,
    EventType,
    FinishReason,
    Message,
    ModelResponse,
    OpenAIProvider,
    SQLiteEventStore,
    ToolResultMode,
    ToolSpec,
    TurnStatus,
)
from nextloop.events.outcome import project_result_content, result_page
from nextloop.events.project import ProjectionState, project_events


def test_incremental_projection_state_matches_full_replay_byte_for_byte() -> (
    None
):
    cfg = config(context_window=100_000_000, output_reserve=0)
    tools = (
        ToolSpec(
            "write",
            "Write one path",
            {"type": "object", "properties": {"path": {"type": "string"}}},
            resources=("workspace",),
        ),
    )
    from test_loop import call as make_call

    events = []

    def ev(seq, event_type, turn=1, step=1, surface_op=None, payload=None):
        from nextloop import Event, SurfaceOp

        return Event(
            session_id="s",
            seq=seq,
            turn=turn,
            step=step,
            attempt=0,
            writer_epoch=1,
            event_id=f"e{seq}",
            event_type=event_type,
            surface_op=surface_op or SurfaceOp.NONE,
            payload=payload or {},
            occurred_at="2026-01-01T00:00:00+00:00",
        )

    from nextloop import SurfaceOp
    from nextloop.events.codec import message_to_data

    events.append(
        ev(
            1,
            EventType.INPUT_ACCEPTED,
            step=0,
            payload={"input_id": "a", "content": "hi"},
        )
    )
    events.append(
        ev(
            2,
            EventType.USER_MESSAGE,
            surface_op=SurfaceOp.APPEND,
            payload={
                "input_id": "a",
                "message": message_to_data(Message(role="user", content="hi")),
            },
        )
    )
    state = ProjectionState(session_id="s", config=cfg, tools=tools)
    surface = []
    seq = 2
    for step in range(1, 35):
        if step == 3:
            seq += 1
            steer = ev(
                seq,
                EventType.INPUT_ACCEPTED,
                step=step,
                payload={"input_id": "st", "content": "steer"},
            )
            events.append(steer)
            surface.append(steer)
            state.feed([steer])
        if step == 4:
            seq += 1
            consumed = ev(
                seq,
                EventType.USER_MESSAGE,
                step=step,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "input_id": "st",
                    "message": message_to_data(
                        Message(role="user", content="steer")
                    ),
                },
            )
            events.append(consumed)
            surface.append(consumed)
            state.feed([consumed])
        seq += 1
        if step == 5:
            assistant = ev(
                seq,
                EventType.ASSISTANT_MESSAGE,
                step=step,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "message": message_to_data(
                        Message(
                            role="assistant", tool_calls=(make_call("write"),)
                        )
                    )
                },
            )
            seq += 1
            rejected = ev(
                seq,
                EventType.TOOL_BATCH_REJECTED,
                step=step,
                payload={"reason": "bad"},
            )
            batch = [assistant, rejected]
            for e in batch:
                surface.append(e)
            state.feed(batch)
            continue
        if step == 10:
            compact = ev(
                seq,
                EventType.COMPACTION,
                step=step,
                surface_op=SurfaceOp.EPOCH,
                payload={"summary": "folded summary"},
            )
            surface = [compact]
            state.feed([compact])
            continue
        assistant = ev(
            seq,
            EventType.ASSISTANT_MESSAGE,
            step=step,
            surface_op=SurfaceOp.APPEND,
            payload={
                "message": message_to_data(
                    Message(role="assistant", tool_calls=(make_call("write"),))
                )
            },
        )
        seq += 1
        result = ev(
            seq,
            EventType.TOOL_RESULT,
            step=step,
            surface_op=SurfaceOp.APPEND,
            payload={
                "message": message_to_data(
                    Message(
                        role="tool",
                        content="written",
                        tool_call_id="c1",
                        name="write",
                    )
                )
            },
        )
        surface.extend([assistant, result])
        state.feed([assistant, result])

        expected = project_events(
            surface, session_id="s", turn=1, step=step, config=cfg, tools=tools
        )
        actual = state.project(turn=1, step=step)
        assert actual.request.messages == expected.request.messages
        assert (
            actual.request.canonical_bytes()
            == expected.request.canonical_bytes()
        )
        assert actual.compaction_reason == expected.compaction_reason


@pytest.mark.asyncio
async def test_large_streaming_tool_arguments_are_linear_time() -> None:
    fragments = ["x" * 18 for _ in range(40_000)]
    lines = []
    for index, fragment in enumerate(fragments):
        chunk = {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_0" if index == 0 else None,
                                "function": {
                                    "name": "write" if index == 0 else None,
                                    "arguments": fragment,
                                },
                            }
                        ]
                    },
                    "finish_reason": "tool_calls"
                    if index == len(fragments) - 1
                    else None,
                }
            ]
        }
        lines.append(f"data: {json.dumps(chunk)}\n\n".encode())
    lines.append(b"data: [DONE]\n\n")

    class _Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for line in lines:
                yield line

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=_Stream())
        )
    )
    provider = OpenAIProvider(
        model_id="m",
        base_url="https://api.example.test/v1",
        api_key="k",
        http_client=client,
    )
    started = time.perf_counter()
    response = await provider.complete(
        CandidateRequest("s", 1, 1, (), ()), attempt=1, cancel=asyncio.Event()
    )
    elapsed = time.perf_counter() - started
    await client.aclose()
    assert len(response.tool_calls[0].arguments) == 720_000
    assert elapsed < 0.80, f"streaming accumulation took {elapsed:.3f}s"


def test_large_tool_result_paging_is_zero_copy() -> None:
    big = "中🙂abc" * 200_000
    started = time.perf_counter()
    for _ in range(20):
        page = result_page(big, 400_000, 1024)
        preview = project_result_content(
            big, ToolResultMode.PREVIEW, "evt", 4096
        )
    elapsed = time.perf_counter() - started
    assert page.next_offset is not None
    assert len(preview.encode("utf-8")) <= 4096 + 8
    assert elapsed < 0.20, f"paging/preview took {elapsed:.3f}s"


@pytest.mark.asyncio
async def test_sqlite_turn_coalesces_step_transactions(
    tmp_path, monkeypatch
) -> None:
    from contextlib import contextmanager

    from nextloop.adapters import sqlite as sqlite_module

    real_write_transaction = sqlite_module.write_transaction
    commits = 0

    @contextmanager
    def counting_write_transaction(connection, *, immediate=True):
        nonlocal commits
        if immediate:
            commits += 1
        with real_write_transaction(connection, immediate=immediate):
            yield

    monkeypatch.setattr(
        sqlite_module, "write_transaction", counting_write_transaction
    )
    store = SQLiteEventStore(str(tmp_path / "tx.db"))
    outcome = await AgentLoop().run(
        context(
            store,
            FakeProvider(
                [
                    *(
                        ModelResponse(
                            tool_calls=(call("write", call_id=f"c{i}"),),
                            finish_reason=FinishReason.TOOL_CALLS,
                        )
                        for i in range(10)
                    ),
                    ModelResponse(content="done"),
                ]
            ),
            registry(),
            FakeDelivery(),
            config=config(context_window=100_000_000, output_reserve=0),
        )
    )
    store.close()
    assert outcome.status == TurnStatus.SUCCEEDED
    assert commits <= 36, f"expected <=36 commits for 10 steps, got {commits}"


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["memory", "sqlite"])
async def test_long_session_startup_and_latest_turn_query_are_bounded(
    backend, tmp_path
) -> None:
    from long_session_benchmark import _seed_history

    from nextloop import InMemoryEventStore, ToolRegistry, TurnContext
    from nextloop.adapters.observing import query_history

    store = (
        InMemoryEventStore()
        if backend == "memory"
        else SQLiteEventStore(str(tmp_path / "long.db"))
    )
    turns = await _seed_history(store, 700)
    started = time.perf_counter()
    records = await query_history(store, "s", from_turn=turns)
    query_ms = (time.perf_counter() - started) * 1000
    assert records
    assert query_ms < 15.0, f"latest-turn query took {query_ms:.2f}ms"

    started = time.perf_counter()
    outcome = await AgentLoop().run(
        TurnContext(
            session_id="s",
            input_id=f"in-{turns + 1}",
            initial_input="hello",
            config=config(),
            store=store,
            provider=FakeProvider([ModelResponse(content="hi")]),
            tools=ToolRegistry(),
            delivery=FakeDelivery(),
        )
    )
    startup_ms = (time.perf_counter() - started) * 1000
    assert outcome.status == TurnStatus.SUCCEEDED
    limit_ms = 80.0 if backend == "memory" else 150.0
    assert startup_ms < limit_ms, f"single-turn startup took {startup_ms:.2f}ms"
    close = getattr(store, "close", None)
    if close is not None:
        close()
