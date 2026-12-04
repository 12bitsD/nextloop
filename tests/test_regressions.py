from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import replace

import pytest
from helpers import (
    FakeDelivery,
    FakeProvider,
    call,
    config,
    context,
    registry,
    request,
)
from test_events import event, message_event
from test_mcp import SERVER
from test_mcp import call as mcp_call
from test_mcp import config as mcp_config

from nextloop import (
    AgentLoop,
    ApprovalPolicy,
    Completed,
    EventType,
    FinishReason,
    InMemoryEventStore,
    InvariantViolation,
    LoopConfig,
    Message,
    ModelResponse,
    ModelUsage,
    NewEvent,
    ObservingEventStore,
    SteerStatus,
    SurfaceOp,
    ToolCall,
    ToolEffect,
    ToolRegistry,
    ToolSpec,
    TurnStatus,
    UncertainHanging,
    UncertainSettled,
)
from nextloop.events.outcome import result_page
from nextloop.events.project import project_events, valid_compaction
from nextloop.events.repair import repair_events
from nextloop.execute.mcp import McpStdioRuntime
from nextloop.execute.preview import PreviewChannel
from nextloop.execute.stdio_transport import StdioProtocolError
from nextloop.testing import InjectedCrash


def assistant_with_call(call_id: str, *, seq: int, step: int):
    return event(
        EventType.ASSISTANT_MESSAGE,
        seq=seq,
        step=step,
        surface=SurfaceOp.APPEND,
        payload={
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"call_id": call_id, "name": "read", "arguments": "{}"}
                ],
            }
        },
    )


def test_recovery_pairs_call_ids_within_their_step():
    events = [
        event(EventType.TURN_START, seq=1),
        event(EventType.STEP_START, seq=2, step=1),
        assistant_with_call("same", seq=3, step=1),
        event(
            EventType.TOOL_RESULT, seq=4, step=1, payload={"call_id": "same"}
        ),
        event(EventType.STEP_END, seq=5, step=1),
        event(EventType.STEP_START, seq=6, step=2),
        assistant_with_call("same", seq=7, step=2),
    ]

    repaired = repair_events(events)

    results = [
        item
        for item in repaired.events
        if item.event_type == EventType.TOOL_RESULT
    ]
    assert len(results) == 1
    assert results[0].step == 2
    assert results[0].payload["outcome"]["kind"] == "skipped"


def test_recovery_does_not_invent_results_for_rejected_batch():
    events = [
        event(EventType.TURN_START, seq=1),
        event(EventType.STEP_START, seq=2),
        assistant_with_call("bad", seq=3, step=1),
        event(
            EventType.TOOL_BATCH_REJECTED,
            seq=4,
            payload={"executed": False},
        ),
    ]

    repaired = repair_events(events)

    assert not any(
        item.event_type == EventType.TOOL_RESULT for item in repaired.events
    )
    assert [item.event_type for item in repaired.events] == [
        EventType.STEP_END,
        EventType.TURN_END,
    ]


@pytest.mark.asyncio
async def test_parallel_truncation_settles_every_call_exactly_once():
    async def read(arguments, ctx):
        if arguments["path"] == "0.txt":
            return UncertainSettled("unknown after exit")
        return "ok"

    calls = tuple(
        call(call_id=f"c{index}", path=f"{index}.txt") for index in range(6)
    )
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=calls, finish_reason=FinishReason.TOOL_CALLS
            ),
            ModelResponse(content="done"),
        ]
    )
    store = InMemoryEventStore()

    outcome = await AgentLoop().run(
        context(store, provider, registry(read_handler=read), FakeDelivery())
    )

    assert outcome.status == TurnStatus.SUCCEEDED
    results = [
        item
        for item in await store.load_recovery("s")
        if item.event_type == EventType.TOOL_RESULT
    ]
    assert [item.payload["call_id"] for item in results] == [
        f"c{index}" for index in range(6)
    ]


@pytest.mark.asyncio
async def test_cancel_at_finalization_boundary_is_not_internal_failure():
    loop = AgentLoop()

    class CancelAfterAssistantStore(InMemoryEventStore):
        async def append(self, session_id, writer_epoch, expected_seq, events):
            committed = await super().append(
                session_id, writer_epoch, expected_seq, events
            )
            if any(
                item.event_type == EventType.ASSISTANT_MESSAGE
                for item in committed
            ):
                loop._active["s"].cancel.set()
            return committed

    store = CancelAfterAssistantStore()
    delivery = FakeDelivery()

    outcome = await loop.run(
        context(
            store,
            FakeProvider([ModelResponse(content="too late")]),
            registry(),
            delivery,
        )
    )

    assert outcome.status == TurnStatus.CANCELLED
    assert delivery.messages == []
    events = await store.load_recovery("s")
    assert not any(
        item.event_type == EventType.FINAL_MESSAGE for item in events
    )
    assert events[-1].payload["status"] == "cancelled"


@pytest.mark.asyncio
async def test_sync_timeout_is_rejected_at_registration_without_execution():
    invoked = []
    tools = ToolRegistry()
    spec = ToolSpec("slow", "Slow", {"type": "object"}, timeout_seconds=0.01)

    with pytest.raises(TypeError, match="slow"):
        tools.register(spec, lambda arguments, ctx: invoked.append(arguments))

    assert invoked == []
    assert tools.catalog() == ()

    tools.register(
        ToolSpec("sync", "Sync", {"type": "object"}),
        lambda arguments, ctx: "ok",
    )
    outcome = await tools.execute(
        ToolCall("c", "sync", "{}"),
        {},
        session_id="s",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert outcome.content == "ok"


@pytest.mark.asyncio
async def test_async_timeout_still_returns_uncertain_with_resource_lock():
    tools = ToolRegistry()
    spec = ToolSpec(
        "slow",
        "Slow",
        {"type": "object"},
        resources=("workspace",),
        timeout_seconds=0.001,
    )

    async def slow(arguments, ctx):
        await asyncio.sleep(1)

    tools.register(spec, slow)
    outcome = await tools.execute(
        ToolCall("c", "slow", "{}"),
        {},
        session_id="s",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )

    assert isinstance(outcome, UncertainHanging)
    assert outcome.resource_locks == ("workspace",)


def preview_tasks():
    return {task for task in asyncio.all_tasks() if not task.done()}


@pytest.mark.asyncio
async def test_reconciliation_budget_failure_closes_step_without_dispatch():
    tools = ToolRegistry()
    invoked = []

    def write(arguments, ctx):
        invoked.append(arguments)
        if len(invoked) == 1:
            return UncertainHanging("unknown", resource_locks=("dynamic",))
        return Completed("duplicate")

    tools.register(
        ToolSpec(
            "write",
            "Retry a write",
            {"type": "object"},
            effect=ToolEffect.IDEMPOTENT,
        ),
        write,
    )
    store = InMemoryEventStore()
    loop = AgentLoop()
    original = await loop.run(
        context(
            store,
            FakeProvider(
                [
                    ModelResponse(
                        tool_calls=(call("write"),),
                        finish_reason=FinishReason.TOOL_CALLS,
                    )
                ]
            ),
            tools,
            FakeDelivery(),
        )
    )
    assert original.status == TurnStatus.BLOCKED
    operation_id = next(
        event.payload["operation_id"]
        for event in await store.load_recovery("s")
        if event.event_type == EventType.TOOL_CALL
    )

    outcome = await loop.retry_operation(
        context(
            store,
            FakeProvider([]),
            tools,
            FakeDelivery(),
            config=config(max_tool_calls=0),
        ),
        operation_id,
    )

    assert outcome.status == TurnStatus.FAILED
    assert outcome.error == "max_tool_calls=0"
    assert len(invoked) == 1
    events = await store.load_recovery("s")
    retry_events = [event for event in events if event.turn == outcome.turn]
    assert [
        event.event_type
        for event in retry_events
        if event.event_type == EventType.TOOL_CALL
    ] == []
    assert (
        sum(event.event_type == EventType.STEP_START for event in retry_events)
        == 1
    )
    assert (
        sum(event.event_type == EventType.STEP_END for event in retry_events)
        == 1
    )
    assert retry_events[-1].payload["reason"] == "budget_exceeded"


@pytest.mark.asyncio
async def test_successful_reconciliation_closes_its_only_step():
    tools = ToolRegistry()
    attempts = []

    def write(arguments, ctx):
        attempts.append(arguments)
        if len(attempts) == 1:
            return UncertainHanging("unknown")
        return Completed("done")

    tools.register(
        ToolSpec(
            "write",
            "Retry a write",
            {"type": "object"},
            effect=ToolEffect.IDEMPOTENT,
        ),
        write,
    )
    store = InMemoryEventStore()
    loop = AgentLoop()
    await loop.run(
        context(
            store,
            FakeProvider(
                [
                    ModelResponse(
                        tool_calls=(call("write"),),
                        finish_reason=FinishReason.TOOL_CALLS,
                    )
                ]
            ),
            tools,
            FakeDelivery(),
        )
    )
    operation_id = next(
        event.payload["operation_id"]
        for event in await store.load_recovery("s")
        if event.event_type == EventType.TOOL_CALL
    )

    epoch, last_seq, last_turn = await store.attach_writer("s")
    await store.append(
        "s",
        epoch,
        last_seq + 1,
        [
            NewEvent(
                EventType.INPUT_ACCEPTED,
                turn=last_turn + 1,
                step=0,
                payload={"input_id": "later", "content": "leave pending"},
            )
        ],
    )
    outcome = await loop.retry_operation(
        context(store, FakeProvider([]), tools, FakeDelivery()), operation_id
    )

    retry_events = [
        event
        for event in await store.load_recovery("s")
        if event.turn == outcome.turn
    ]
    assert outcome.status == TurnStatus.SUCCEEDED
    assert (
        sum(event.event_type == EventType.STEP_START for event in retry_events)
        == 1
    )
    assert (
        sum(event.event_type == EventType.STEP_END for event in retry_events)
        == 1
    )
    assert [
        item.input_id for item in await loop.pending_inputs("s", store)
    ] == ["later"]
    assert (
        await loop.steer_result("s", "closed")
    ).status == SteerStatus.TURN_CLOSED


@pytest.mark.asyncio
async def test_resume_steer_continuation_does_not_leak_preview_worker():
    loop = AgentLoop()
    store = InMemoryEventStore()
    tools = ToolRegistry()

    async def write(arguments, ctx):
        await loop.steer("s", "continue with this", input_id="resume-steer")
        return Completed("intermediate", concludes_turn=True)

    tools.register(
        ToolSpec(
            "write", "Write", {"type": "object"}, approval=ApprovalPolicy("v1")
        ),
        write,
    )
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=(call("write"),),
                finish_reason=FinishReason.TOOL_CALLS,
            ),
            ModelResponse(content="done"),
        ]
    )
    pending = await loop.run(context(store, provider, tools, FakeDelivery()))
    operation_id = next(
        event.payload["items"][0]["operation_id"]
        for event in await store.load_recovery("s")
        if event.event_type == EventType.APPROVAL_REQUESTED
    )
    baseline = preview_tasks()

    class Sink:
        def publish(self, event):
            return None

    outcome = await loop.resume(
        context(store, provider, tools, FakeDelivery(), preview=Sink()),
        decisions={operation_id: True},
    )

    assert pending.status == TurnStatus.APPROVAL_PENDING
    assert outcome.status == TurnStatus.SUCCEEDED
    assert preview_tasks() == baseline
    assert (
        await loop.steer_result("s", "closed")
    ).status == SteerStatus.TURN_CLOSED


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["resume", "retry"])
async def test_resume_and_retry_reject_empty_input_id_before_commit(method):
    store = InMemoryEventStore()
    loop = AgentLoop()
    ctx = context(
        store, FakeProvider([]), registry(), FakeDelivery(), input_id=" "
    )

    with pytest.raises(ValueError, match="input_id"):
        if method == "resume":
            await loop.resume(ctx, reject_all=True)
        else:
            await loop.retry_operation(ctx, "missing")

    assert await store.load_recovery("s") == ()


def test_compaction_validity_compares_replaced_bytes_with_summary_and_context():
    working_context = Message(
        role="user",
        content="记住当前状态",
        provider_data={"working_context": {"action": "set", "scope": "turn"}},
    )
    projection = project_events(
        [message_event(working_context.content, seq=1, kind="set")],
        session_id="s",
        turn=1,
        step=1,
        config=LoopConfig(system_prompt="system"),
        tools=(),
    )
    assistant = Message(
        role="assistant",
        tool_calls=(ToolCall("c", "read", '{"value":"' + "x" * 500 + '"}'),),
        provider_data={"reasoning": "y" * 500},
    )
    projection = replace(
        projection,
        request=replace(
            projection.request,
            messages=(*projection.request.messages, assistant, working_context),
        ),
    )

    assert valid_compaction("short summary", projection)
    assert not valid_compaction("", projection)
    assert not valid_compaction("长" * 1000, projection)


@pytest.mark.asyncio
async def test_deadline_bounds_hanging_delivery_and_preserves_recovery():
    class HangingDelivery:
        async def deliver(self, message):
            await asyncio.Event().wait()

    store = InMemoryEventStore()
    loop = AgentLoop()
    started = time.monotonic()
    outcome = await asyncio.wait_for(
        loop.run(
            context(
                store,
                FakeProvider([ModelResponse(content="committed")]),
                registry(),
                HangingDelivery(),
                config=config(turn_deadline_seconds=0.01),
            )
        ),
        timeout=0.5,
    )

    assert outcome.status == TurnStatus.DELIVERY_UNKNOWN
    assert outcome.error == "turn_deadline_exceeded"
    assert time.monotonic() - started < 0.5
    delivery = FakeDelivery()
    recovered = await loop.recover("s", store, delivery)
    assert recovered.delivered_final_ids == (outcome.final_message_id,)
    assert delivery.messages[0].content == "committed"


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [-1, True, 1.5])
async def test_invalid_usage_fails_closed_without_delivery(invalid):
    delivery = FakeDelivery()
    store = InMemoryEventStore()
    outcome = await AgentLoop().run(
        context(
            store,
            FakeProvider(
                [
                    ModelResponse(
                        content="bad", usage=ModelUsage(input_tokens=invalid)
                    )
                ]
            ),
            registry(),
            delivery,
            config=config(max_input_tokens=10),
        )
    )

    assert outcome.status == TurnStatus.FAILED
    assert outcome.error == "budget_usage_invalid"
    assert delivery.messages == []
    end = (await store.load_recovery("s"))[-1]
    assert end.payload["reason"] == "budget_usage_invalid"
    assert end.payload["budget"]["input_tokens"] == 0


@pytest.mark.asyncio
async def test_blocking_sink_does_not_block_turn_event_loop():
    class BlockingSink:
        def publish(self, event):
            time.sleep(0.2)

    started = time.monotonic()
    outcome = await AgentLoop().run(
        context(
            InMemoryEventStore(),
            FakeProvider([ModelResponse(content="done")]),
            registry(),
            FakeDelivery(),
            preview=BlockingSink(),
        )
    )

    assert outcome.status == TurnStatus.SUCCEEDED
    assert time.monotonic() - started < 0.6


@pytest.mark.asyncio
async def test_preview_overflow_keeps_latest_control_event():
    class Sink:
        def __init__(self):
            self.events = []
            self.entered = threading.Event()
            self.release = threading.Event()

        def publish(self, event):
            self.entered.set()
            self.release.wait(1)
            self.events.append(event)

    sink = Sink()
    channel = PreviewChannel(sink, max_queue_size=1)
    channel.attempt_started(request(), 1, streaming=True)
    await asyncio.sleep(0.02)
    for _ in range(20):
        # bits:allow(BCS007): Python has no brace blocks
        channel.delta(request(), 1, {"channel": "content", "delta": "x"})
    sink.release.set()
    await asyncio.sleep(0.05)
    channel.attempt_ended(
        request(), 1, status="response", response=ModelResponse(content="done")
    )
    await channel.close()

    kinds = [event.kind for event in sink.events]
    assert "reset" in kinds
    assert "attempt_ended" in kinds


@pytest.mark.asyncio
async def test_mcp_rejects_invalid_schema_and_capabilities(tmp_path):
    invalid_schema = tmp_path / "invalid_schema.py"
    invalid_schema.write_text(
        SERVER.replace(
            '"type": "object", "properties"',
            '"type": "definitely-invalid", "properties"',
            1,
        )
    )
    runtime = McpStdioRuntime(mcp_config(invalid_schema))
    with pytest.raises(StdioProtocolError, match="invalid inputSchema"):
        await runtime.start()

    invalid_capabilities = tmp_path / "invalid_capabilities.py"
    invalid_capabilities.write_text(
        SERVER.replace('"capabilities": {"tools": {}}', '"capabilities": []')
    )
    runtime = McpStdioRuntime(mcp_config(invalid_capabilities))
    with pytest.raises(StdioProtocolError, match="does not support Tools"):
        await runtime.start()


@pytest.mark.asyncio
async def test_mcp_concurrent_calls_use_unique_request_ids(tmp_path):
    server = tmp_path / "server.py"
    server.write_text(SERVER)
    runtime = McpStdioRuntime(mcp_config(server))
    await runtime.start()

    first, second = await asyncio.gather(
        mcp_call(runtime, "echo", {"text": "one"}),
        mcp_call(runtime, "echo", {"text": "two"}),
    )

    assert first.content == "one"
    assert second.content == "two"
    await runtime.close()


@pytest.mark.asyncio
async def test_exporter_optional_lifecycle_and_ownership():
    class Exporter:
        def __init__(self):
            self.calls = []

        def export(self, trace):
            self.calls.append("export")

        def flush(self):
            self.calls.append("flush")

        def close(self):
            self.calls.append("close")

    owned = Exporter()
    store = ObservingEventStore(
        InMemoryEventStore(), [owned], close_exporters=[owned]
    )
    await store.flush()
    await store.close()
    assert owned.calls == ["flush", "flush", "close"]

    external = Exporter()
    store = ObservingEventStore(InMemoryEventStore(), [external])
    await store.close()
    assert external.calls == ["flush"]


def test_utf8_pages_always_make_progress():
    first = result_page("牢大", 0, 1)
    assert first.content == "牢"
    assert first.next_offset == 3
    second = result_page("牢大", first.next_offset, 1)
    assert second.content == "大"
    assert second.next_offset is None


@pytest.mark.asyncio
async def test_retry_releases_dynamic_outcome_locks():
    tools = ToolRegistry()
    attempts = []

    def write(arguments, ctx):
        attempts.append(ctx.operation_id)
        if len(attempts) == 1:
            return UncertainHanging("unknown", resource_locks=("dynamic",))
        return Completed("done")

    tools.register(
        ToolSpec(
            "write",
            "Retry a write",
            {"type": "object"},
            effect=ToolEffect.IDEMPOTENT,
        ),
        write,
    )
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=(call("write"),),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        ]
    )
    store = InMemoryEventStore()
    loop = AgentLoop()
    outcome = await loop.run(context(store, provider, tools, FakeDelivery()))
    assert outcome.status == "blocked"
    operation_id = next(
        event.payload["operation_id"]
        for event in await store.load_recovery("s")
        if event.event_type == EventType.TOOL_CALL
    )

    reconciled = await loop.retry_operation(
        context(store, FakeProvider([]), tools, FakeDelivery()), operation_id
    )

    assert reconciled.status == "succeeded"
    assert await loop.resource_locks("s", store) == frozenset()


@pytest.mark.asyncio
async def test_uncertain_reconciliation_can_be_retried_then_closes():
    tools = ToolRegistry()
    attempts = []

    def write(arguments, ctx):
        attempts.append(ctx.operation_id)
        if len(attempts) == 1:
            raise InjectedCrash("original")
        if len(attempts) == 2:
            return UncertainHanging(
                "still unknown", resource_locks=("dynamic",)
            )
        return Completed("done")

    tools.register(
        ToolSpec(
            "write",
            "Retry a write",
            {"type": "object"},
            effect=ToolEffect.IDEMPOTENT,
        ),
        write,
    )
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=(call("write"),),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        ]
    )
    store = InMemoryEventStore()
    loop = AgentLoop()
    with pytest.raises(InjectedCrash):
        await loop.run(context(store, provider, tools, FakeDelivery()))
    await loop.recover("s", store, FakeDelivery())
    operation_id = next(
        event.payload["operation_id"]
        for event in await store.load_recovery("s")
        if event.event_type == EventType.TOOL_CALL
    )

    first = await loop.retry_operation(
        context(store, FakeProvider([]), tools, FakeDelivery()), operation_id
    )
    second = await loop.retry_operation(
        context(store, FakeProvider([]), tools, FakeDelivery()), operation_id
    )

    assert first.status == "blocked"
    assert second.status == "succeeded"
    assert await loop.resource_locks("s", store) == frozenset()
    assert len(attempts) == 3
    with pytest.raises(InvariantViolation, match="already reconciled"):
        await loop.retry_operation(
            context(store, FakeProvider([]), tools, FakeDelivery()),
            operation_id,
        )


@pytest.mark.asyncio
async def test_concurrent_reconciliation_has_one_winner():
    tools = ToolRegistry()
    attempts = []

    def write(arguments, ctx):
        attempts.append(ctx.operation_id)
        if len(attempts) == 1:
            raise InjectedCrash("original")
        return Completed("done")

    tools.register(
        ToolSpec(
            "write",
            "Retry a write",
            {"type": "object"},
            effect=ToolEffect.IDEMPOTENT,
        ),
        write,
    )
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=(call("write"),),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        ]
    )
    store = InMemoryEventStore()
    loop = AgentLoop()
    with pytest.raises(InjectedCrash):
        await loop.run(context(store, provider, tools, FakeDelivery()))
    await loop.recover("s", store, FakeDelivery())
    operation_id = next(
        event.payload["operation_id"]
        for event in await store.load_recovery("s")
        if event.event_type == EventType.TOOL_CALL
    )

    outcomes = await asyncio.gather(
        loop.retry_operation(
            context(store, FakeProvider([]), tools, FakeDelivery()),
            operation_id,
        ),
        loop.retry_operation(
            context(store, FakeProvider([]), tools, FakeDelivery()),
            operation_id,
        ),
        return_exceptions=True,
    )

    assert (
        sum(isinstance(outcome, InvariantViolation) for outcome in outcomes)
        == 1
    )
    assert sum(not isinstance(outcome, Exception) for outcome in outcomes) == 1
    assert len(attempts) == 2
    events = await store.load_recovery("s")
    assert (
        sum(
            event.event_type == EventType.RECONCILIATION_RESULT
            for event in events
        )
        == 1
    )
