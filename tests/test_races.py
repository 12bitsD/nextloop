from __future__ import annotations

import asyncio

import pytest
from helpers import (
    FakeDelivery,
    FakeProvider,
    approval_tools,
    call,
    context,
    registry,
)

from nextloop import (
    AgentLoop,
    EventType,
    FinishReason,
    InMemoryEventStore,
    InvariantViolation,
    ModelResponse,
    ProviderError,
    SQLiteEventStore,
    SteerStatus,
    TurnStatus,
    UncertainHanging,
)
from nextloop.execute.preview import PreviewChannel


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("succeeded", TurnStatus.SUCCEEDED),
        ("failed", TurnStatus.FAILED),
        ("cancelled", TurnStatus.CANCELLED),
        ("blocked", TurnStatus.BLOCKED),
        ("approval_pending", TurnStatus.APPROVAL_PENDING),
        ("delivery_unknown", TurnStatus.DELIVERY_UNKNOWN),
    ],
)
async def test_every_terminal_status_closes_steer(scenario, expected):
    class SteerOnTurnEnd(InMemoryEventStore):
        def __init__(self):
            super().__init__()
            self.steer_task = None

        async def append(self, session_id, writer_epoch, expected_seq, events):
            committed = await super().append(
                session_id, writer_epoch, expected_seq, events
            )
            if self.steer_task is None and any(
                event.event_type == EventType.TURN_END for event in committed
            ):
                self.steer_task = asyncio.create_task(
                    loop.steer_result("s", "late")
                )
            return committed

    store = SteerOnTurnEnd()
    loop = AgentLoop()
    delivery = FakeDelivery(failures=int(scenario == "delivery_unknown"))
    tools = (
        approval_tools([])
        if scenario == "approval_pending"
        else registry(
            write_handler=lambda arguments, ctx: UncertainHanging("unknown")
        )
    )
    if scenario in ("blocked", "approval_pending"):
        responses = [
            ModelResponse(
                tool_calls=(call("write"),),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        ]
    elif scenario == "failed":
        responses = [ProviderError("terminal")]
    elif scenario == "cancelled":
        responses = [ModelResponse(finish_reason=FinishReason.CANCELLED)]
    else:
        responses = [ModelResponse(content="done")]

    outcome = await loop.run(
        context(store, FakeProvider(responses), tools, delivery)
    )

    assert outcome.status == expected
    assert store.steer_task is not None
    assert (
        await asyncio.wait_for(store.steer_task, timeout=1)
    ).status == SteerStatus.TURN_CLOSED


@pytest.mark.asyncio
async def test_repeated_caller_cancellation_finishes_frame_cleanup():
    started = asyncio.Event()

    async def respond(**kwargs):
        started.set()
        await asyncio.Event().wait()

    loop = AgentLoop()
    store = InMemoryEventStore()

    class Sink:
        def publish(self, event):
            return None

    baseline = set(asyncio.all_tasks())
    running = asyncio.create_task(
        loop.run(
            context(
                store,
                FakeProvider([respond]),
                registry(),
                FakeDelivery(),
                preview=Sink(),
            )
        )
    )
    await started.wait()
    running.cancel()
    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await running
    assert set(asyncio.all_tasks()) == baseline
    assert (
        await loop.steer_result("s", "closed")
    ).status == SteerStatus.TURN_CLOSED


@pytest.mark.asyncio
async def test_preview_close_failure_still_removes_active_execution(
    monkeypatch,
):
    class BrokenPreview(PreviewChannel):
        async def close(self):
            raise RuntimeError("preview close failed")

    monkeypatch.setattr("nextloop.driver.PreviewChannel", BrokenPreview)
    loop = AgentLoop()
    store = InMemoryEventStore()

    class Sink:
        def publish(self, event):
            return None

    with pytest.raises(RuntimeError, match="preview close failed"):
        await loop.run(
            context(
                store,
                FakeProvider([ModelResponse(content="done")]),
                registry(),
                FakeDelivery(),
                preview=Sink(),
            )
        )

    assert (
        await loop.steer_result("s", "closed")
    ).status == SteerStatus.TURN_CLOSED


@pytest.mark.asyncio
async def test_provider_initiated_cancellation_returns_cancelled_outcome():
    store = InMemoryEventStore()

    outcome = await AgentLoop().run(
        context(
            store,
            FakeProvider([asyncio.CancelledError()]),
            registry(),
            FakeDelivery(),
        )
    )

    assert outcome.status == TurnStatus.CANCELLED
    events = await store.load_recovery("s")
    assert any(
        event.event_type == EventType.ASSISTANT_ATTEMPT
        and event.payload.get("status") == "cancelled"
        for event in events
    )


@pytest.mark.asyncio
async def test_pre_commit_steer_continues_successful_candidate():
    loop = AgentLoop()
    store = InMemoryEventStore()

    async def first(**kwargs):
        assert (
            await loop.steer_result("s", "continue")
        ).status == SteerStatus.ACCEPTED
        return ModelResponse(content="first candidate")

    outcome = await loop.run(
        context(
            store,
            FakeProvider([first, ModelResponse(content="combined")]),
            registry(),
            FakeDelivery(),
        )
    )

    assert outcome.status == TurnStatus.SUCCEEDED
    assert outcome.step == 2
    assert (
        await loop.steer_result("s", "closed")
    ).status == SteerStatus.TURN_CLOSED
    assert await loop.pending_inputs("s", store) == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "expected", "after_status"),
    [
        ("failed", TurnStatus.FAILED, SteerStatus.TURN_CLOSED),
        ("cancelled", TurnStatus.CANCELLED, SteerStatus.TURN_CLOSED),
        ("blocked", TurnStatus.BLOCKED, SteerStatus.TURN_CLOSED),
        (
            "approval_pending",
            TurnStatus.APPROVAL_PENDING,
            SteerStatus.APPROVAL_PENDING,
        ),
    ],
)
async def test_pre_commit_steer_preserves_pending_for_next_turn(
    scenario, expected, after_status
):
    loop = AgentLoop()
    store = InMemoryEventStore()

    async def inject():
        assert (
            await loop.steer_result("s", "pre-terminal")
        ).status == SteerStatus.ACCEPTED

    tools = approval_tools([]) if scenario == "approval_pending" else registry()
    if scenario == "blocked":

        async def write(arguments, ctx):
            await inject()
            return UncertainHanging("unknown")

        tools = registry(write_handler=write)
        responses = [
            ModelResponse(
                tool_calls=(call("write"),),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        ]
    elif scenario == "approval_pending":

        async def respond(**kwargs):
            await inject()
            return ModelResponse(
                tool_calls=(call("write"),),
                finish_reason=FinishReason.TOOL_CALLS,
            )

        responses = [respond]
    elif scenario == "failed":

        async def respond(**kwargs):
            await inject()
            raise ProviderError("terminal")

        responses = [respond]
    else:

        async def respond(**kwargs):
            await inject()
            return ModelResponse(finish_reason=FinishReason.CANCELLED)

        responses = [respond]

    outcome = await loop.run(
        context(store, FakeProvider(responses), tools, FakeDelivery())
    )

    assert outcome.status == expected
    assert (await loop.steer_result("s", "after")).status == after_status
    assert [item.content for item in await loop.pending_inputs("s", store)] == [
        "pre-terminal"
    ]


@pytest.mark.asyncio
async def test_late_invalid_resume_does_not_fence_legal_active_turn(tmp_path):
    path = str(tmp_path / "resume-race.sqlite3")

    class DelayedAttachStore(SQLiteEventStore):
        def __init__(self):
            super().__init__(path, owner_id="owner", lease_seconds=10)
            self.attach_started = asyncio.Event()
            self.allow_attach = asyncio.Event()

        async def attach_writer_checked(
            self, session_id, check, *, force=False, initial_events=()
        ):
            self.attach_started.set()
            await self.allow_attach.wait()
            return await super().attach_writer_checked(
                session_id, check, force=force, initial_events=initial_events
            )

    invoked = []
    tools = approval_tools(invoked)
    initial_store = SQLiteEventStore(path, owner_id="owner", lease_seconds=10)
    initial_provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=(call("write"),),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        ]
    )
    await AgentLoop().run(
        context(initial_store, initial_provider, tools, FakeDelivery())
    )
    operation_id = next(
        event.payload["items"][0]["operation_id"]
        for event in await initial_store.load_recovery("s")
        if event.event_type == EventType.APPROVAL_REQUESTED
    )
    model_started = asyncio.Event()
    finish_model = asyncio.Event()

    async def finish_turn(**kwargs):
        model_started.set()
        await finish_model.wait()
        return ModelResponse(content="done")

    late_store = DelayedAttachStore()
    legal_store = SQLiteEventStore(path, owner_id="owner", lease_seconds=10)
    legal_loop = AgentLoop()
    late_loop = AgentLoop()
    legal = legal_loop.resume(
        context(
            legal_store, FakeProvider([finish_turn]), tools, FakeDelivery()
        ),
        decisions={operation_id: True},
    )
    await asyncio.sleep(0)
    late = asyncio.create_task(
        late_loop.resume(
            context(late_store, FakeProvider([]), tools, FakeDelivery()),
            decisions={operation_id: True},
        )
    )
    await late_store.attach_started.wait()
    legal_started = asyncio.create_task(legal)
    await model_started.wait()
    late_store.allow_attach.set()

    with pytest.raises(InvariantViolation, match="No pending approval"):
        await late
    finish_model.set()
    outcome = await legal_started

    assert outcome.status == TurnStatus.SUCCEEDED
    assert len(invoked) == 1
    initial_store.close()
    late_store.close()
    legal_store.close()
