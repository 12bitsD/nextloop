from __future__ import annotations

import pytest
from helpers import FakeDelivery, FakeProvider, call, config, context, registry
from projection_benchmark import run_benchmark

from nextloop import (
    AgentLoop,
    Event,
    EventType,
    FinishReason,
    InMemoryEventStore,
    InvariantViolation,
    ModelResponse,
    SurfaceOp,
    TurnStatus,
)
from nextloop.events.project import compaction_events

TIMESTAMP = "2026-01-01T00:00:00+00:00"


def event(event_type, seq, turn, step, payload):
    return Event(
        session_id="s",
        seq=seq,
        turn=turn,
        step=step,
        attempt=0,
        writer_epoch=1,
        event_id=f"evt-{seq}",
        event_type=event_type,
        surface_op=SurfaceOp.APPEND,
        payload=payload,
        occurred_at=TIMESTAMP,
    )


def assistant(operation_id="op-1"):
    return event(
        EventType.ASSISTANT_MESSAGE,
        1,
        1,
        1,
        {
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "call_id": "call-1",
                        "name": "write",
                        "arguments": "{}",
                        "operation_id": operation_id,
                    }
                ],
            }
        },
    )


def result(operation_id="op-1"):
    return event(
        EventType.TOOL_RESULT,
        2,
        2,
        1,
        {
            "call_id": "call-1",
            "operation_id": operation_id,
            "origin_turn": 1,
            "origin_step": 1,
            "message": {
                "role": "tool",
                "content": "done",
                "tool_call_id": "call-1",
            },
            "outcome": {"kind": "completed", "content": "done"},
        },
    )


def test_compaction_records_real_source_range_and_pairs_across_turns():
    events = compaction_events("short", [assistant(), result()], turn=3, step=1)

    assert events[0].payload["source_seqs"] == [[1, 2]]


def test_compaction_rejects_unpaired_tool_intent():
    with pytest.raises(InvariantViolation, match="unresolved Tool Intent"):
        compaction_events("short", [assistant()], turn=2, step=1)


@pytest.mark.asyncio
async def test_10k_projection_parity(tmp_path):
    report = await run_benchmark(tmp_path)

    assert report["events"] == 10_505
    assert report["surface_events"] == 1_502
    assert report["trace_records"] == 3_001
    assert report["memory_sqlite_projection_parity"] is True
    assert report["memory_sqlite_trace_payload_parity"] is True
    assert report["incremental_trace_parity"] is True
    assert report["required_content_preserved"] is True


class CountingStore(InMemoryEventStore):
    def __init__(self):
        super().__init__()
        self.surface_reads = 0

    async def load_surface(self, session_id):
        self.surface_reads += 1
        return await super().load_surface(session_id)


@pytest.mark.asyncio
async def test_surface_is_loaded_once_per_turn():
    store = CountingStore()
    loop = AgentLoop()
    first = await loop.run(
        context(
            store,
            FakeProvider(
                [
                    ModelResponse(
                        tool_calls=(call(),),
                        finish_reason=FinishReason.TOOL_CALLS,
                    ),
                    ModelResponse(content="one"),
                ]
            ),
            registry(),
            FakeDelivery(),
        )
    )
    second = await loop.run(
        context(
            store,
            FakeProvider([ModelResponse(content="two")]),
            registry(),
            FakeDelivery(),
        )
    )

    assert first.status == TurnStatus.SUCCEEDED
    assert second.status == TurnStatus.SUCCEEDED
    assert store.surface_reads == 2


@pytest.mark.asyncio
async def test_compaction_reuses_committed_surface_snapshot():
    store = CountingStore()
    provider = FakeProvider(
        [ModelResponse(content="short summary"), ModelResponse(content="done")]
    )

    outcome = await AgentLoop().run(
        context(
            store,
            provider,
            registry(),
            FakeDelivery(),
            initial_input="x" * 5000,
            config=config(
                compaction_prompt="compact",
                context_window=1000,
                output_reserve=0,
            ),
        )
    )

    assert outcome.status == TurnStatus.SUCCEEDED
    assert store.surface_reads == 1
    assert (
        provider.requests[1].messages[-1].content
        == "[Task summary]\nshort summary"
    )
