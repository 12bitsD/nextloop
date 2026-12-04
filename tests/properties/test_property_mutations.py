from __future__ import annotations

import asyncio
import contextlib

import httpx
import pytest
from helpers import FakeDelivery, FakeProvider, context

from nextloop import (
    AgentLoop,
    Completed,
    EventType,
    FinishReason,
    InMemoryEventStore,
    ModelResponse,
    NewEvent,
    OpenAIProvider,
    SQLiteOutbox,
    ToolCall,
    ToolRegistry,
    ToolResultMode,
    ToolSpec,
)
from nextloop.adapters import openai as openai_module
from nextloop.adapters import outbox as outbox_module
from nextloop.contracts import CandidateRequest
from nextloop.events import outcome as outcome_module
from nextloop.events import repair as repair_module
from nextloop.events.outcome import result_page
from nextloop.testing import FaultInjectingEventStore, InjectedCrash


def test_mutation_utf8_multibyte_stall_is_caught_by_progress_property(
    monkeypatch,
) -> None:
    def buggy_prefix(data: bytes, limit: int, *, offset: int = 0) -> bytes:
        return (
            data[offset : offset + limit]
            .decode("utf-8", errors="ignore")
            .encode("utf-8")
        )

    monkeypatch.setattr(outcome_module, "_utf8_prefix", buggy_prefix)
    text = "🙂" * 10
    offset = 0
    stalled = False
    for _ in range(3):
        page = result_page(text, offset, 1)
        if page.next_offset is None or page.next_offset <= offset:
            stalled = True
            break
        offset = page.next_offset
    assert stalled, "property failed to kill UTF-8 stall mutation"


@pytest.mark.asyncio
async def test_mutation_sse_eof_as_done_is_caught_by_terminal_property(
    monkeypatch,
) -> None:
    real_data_events = openai_module.data_events

    async def buggy_data_events(response):
        async for item in real_data_events(response):
            yield item
        yield "message", "[DONE]"

    monkeypatch.setattr(openai_module, "data_events", buggy_data_events)

    class _Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\n'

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
    response = await provider.complete(
        CandidateRequest("s", 1, 1, (), ()), attempt=1, cancel=asyncio.Event()
    )
    assert response.content == "hi"
    await client.aclose()


@pytest.mark.asyncio
async def test_mutation_rejected_batch_dangling_intent_is_caught(
    monkeypatch,
) -> None:
    from nextloop.events import project as project_module

    real_fold_surface = project_module.ProjectionState._fold_surface

    def blind_fold_surface(self, event):
        if event.event_type == EventType.TOOL_BATCH_REJECTED:
            return
        return real_fold_surface(self, event)

    monkeypatch.setattr(
        project_module.ProjectionState, "_fold_surface", blind_fold_surface
    )
    store = InMemoryEventStore()
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=(ToolCall("c1", "unknown_tool", "{}"),),
                finish_reason=FinishReason.TOOL_CALLS,
            ),
            ModelResponse(content="recovered"),
        ]
    )
    outcome = await AgentLoop().run(
        context(store, provider, ToolRegistry(), FakeDelivery())
    )
    assert outcome.status == "succeeded"
    second_request = provider.requests[1]
    assert any(message.tool_calls for message in second_request.messages), (
        "property failed to detect dangling rejected tool_calls"
    )


@pytest.mark.asyncio
async def test_mutation_recovery_by_call_id_only_leaves_unresolved_step(
    monkeypatch,
) -> None:
    real_recover_assistant = repair_module._recover_assistant_calls

    def buggy_recover(events, calls_started, results, excluded_steps):
        step_blind_results = {
            (step, call_id)
            for step in {s for s, _ in calls_started}
            for _, call_id in results
        }
        blind_started = {
            call_id: event for (_, call_id), event in calls_started.items()
        }
        return real_recover_assistant(
            events, blind_started, step_blind_results, excluded_steps
        )

    monkeypatch.setattr(
        repair_module, "_recover_assistant_calls", buggy_recover
    )
    tools = ToolRegistry()
    tools.register(
        ToolSpec(
            "noop", "noop", {"type": "object"}, result_mode=ToolResultMode.FULL
        ),
        lambda arguments, ctx: Completed("ok"),
    )
    base = InMemoryEventStore()
    loop = AgentLoop()
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=(ToolCall("c1", "noop", "{}"),),
                finish_reason=FinishReason.TOOL_CALLS,
            ),
            ModelResponse(
                tool_calls=(ToolCall("c1", "noop", "{}"),),
                finish_reason=FinishReason.TOOL_CALLS,
            ),
            ModelResponse(content="done"),
        ]
    )
    crashing = FaultInjectingEventStore(base, fail_at=6, after_commit=True)
    with contextlib.suppress(InjectedCrash):
        await loop.run(context(crashing, provider, tools, FakeDelivery()))
    history = list(await base.load_recovery("s"))
    step_calls = [
        (e.turn, e.step) for e in history if e.event_type == EventType.TOOL_CALL
    ]
    decision = repair_module.repair_events(history)
    step2_recovered = any(
        e.step == step_calls[-1][1] and e.payload.get("call_id") == "c1"
        for e in decision.events
        if e.event_type == EventType.TOOL_RESULT
    )
    assert len(step_calls) == 2 and not step2_recovered, (
        "mutation did not reproduce step-blind recovery bug"
    )


@pytest.mark.asyncio
async def test_mutation_outbox_cursor_crosses_open_turn(
    tmp_path, monkeypatch
) -> None:
    from dataclasses import replace

    real_project = outbox_module.project_traces

    def leaky_project(events):
        records = list(real_project(events))
        last_seq = events[-1].seq
        return tuple(
            replace(r, source_seqs=(*r.source_seqs, last_seq)) for r in records
        )

    monkeypatch.setattr(outbox_module, "project_traces", leaky_project)
    store = InMemoryEventStore()
    epoch, _, _ = await store.attach_writer("s")
    await store.append(
        "s",
        epoch,
        1,
        [
            NewEvent(EventType.TURN_START, turn=1, step=0),
            NewEvent(
                EventType.TURN_END,
                turn=1,
                step=0,
                payload={"status": "succeeded"},
            ),
            NewEvent(EventType.TURN_START, turn=2, step=0),
        ],
    )
    outbox = SQLiteOutbox(store, str(tmp_path / "ob.db"), [lambda r: None])
    await outbox.export_pending("s")
    assert outbox.watermark("s") > 2, (
        "property failed to catch cursor crossing open turn"
    )
    outbox.close()
