from __future__ import annotations

import asyncio
import random

import pytest
from helpers import FakeDelivery, FakeProvider, config, context

from nextloop import (
    AgentLoop,
    ApprovalPolicy,
    Completed,
    EventType,
    FinishReason,
    InMemoryEventStore,
    ModelResponse,
    SQLiteEventStore,
    ToolCall,
    ToolEffect,
    ToolExecutionMode,
    ToolRegistry,
    ToolSpec,
)
from nextloop.events.approval import pending_approval
from nextloop.events.repair import repair_events
from nextloop.testing import (
    FaultInjectingDeliveryOwner,
    FaultInjectingEventStore,
    FaultInjectingToolRuntime,
    InjectedCrash,
)


def _scenario_tools(rng: random.Random, invoked: list[str]) -> ToolRegistry:
    tools = ToolRegistry()
    gated = rng.choice([True, False])

    async def read_handler(arguments, ctx):
        invoked.append(f"read:{ctx.operation_id}")
        await asyncio.sleep(0)
        return Completed("data")

    def write_handler(arguments, ctx):
        invoked.append(f"write:{ctx.operation_id}")
        if rng_outcome[0] == "error":
            return Completed("boom", is_error=True)
        return Completed("written")

    rng_outcome = [rng.choice(["ok", "ok", "error"])]
    tools.register(
        ToolSpec(
            "read",
            "read",
            {"type": "object"},
            mode=ToolExecutionMode.PARALLEL,
            effect=ToolEffect.READ_ONLY,
        ),
        read_handler,
    )
    tools.register(
        ToolSpec(
            "write",
            "write",
            {"type": "object"},
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.NON_IDEMPOTENT,
            resources=("fs",),
            approval=ApprovalPolicy("v1") if gated else None,
        ),
        write_handler,
    )
    return tools


def _script(rng: random.Random) -> list[ModelResponse]:
    names = ["write", "read", "read"]
    rng.shuffle(names)
    batch = tuple(
        ToolCall(f"c{idx}", name, "{}") for idx, name in enumerate(names, 1)
    )
    return [
        ModelResponse(tool_calls=batch, finish_reason=FinishReason.TOOL_CALLS),
        ModelResponse(
            tool_calls=(ToolCall("c1", "read", "{}"),),
            finish_reason=FinishReason.TOOL_CALLS,
        ),
        ModelResponse(content="done"),
    ]


async def _run_with_crash(
    backend: str, seed: int, point: tuple[str, int, bool], tmp_path
):
    rng = random.Random(seed)
    invoked: list[str] = []
    tools = _scenario_tools(rng, invoked)
    script = _script(random.Random(seed + 1000))
    base = (
        InMemoryEventStore()
        if backend == "memory"
        else SQLiteEventStore(str(tmp_path / f"{backend}.db"))
    )
    kind, at, after = point
    store = (
        FaultInjectingEventStore(base, fail_at=at, after_commit=after)
        if kind == "store"
        else base
    )
    runtime = (
        FaultInjectingToolRuntime(tools, fail_at=at, after_execute=after)
        if kind == "tool"
        else tools
    )
    delivery = FakeDelivery()
    crashing_delivery = (
        FaultInjectingDeliveryOwner(delivery, fail_at=at, after_delivery=after)
        if kind == "delivery"
        else delivery
    )
    loop = AgentLoop()
    provider = FakeProvider(list(script))
    cfg = config()
    error_type = None
    try:
        outcome = await loop.run(
            context(store, provider, runtime, crashing_delivery, config=cfg)
        )
        if outcome.status == "approval_pending":
            request = pending_approval(await base.load_recovery("s"))
            assert request is not None
            decisions = {item.operation_id: True for item in request.items}
            outcome = await loop.resume(
                context(
                    store,
                    provider,
                    runtime,
                    crashing_delivery,
                    config=cfg,
                    input_id="resume",
                ),
                decisions=decisions,
            )
        status = outcome.status
    except InjectedCrash:
        status = "crash"
    except Exception as exc:
        status = "error"
        error_type = type(exc)

    invocations_before = list(invoked)
    recovery = await loop.recover("s", base, FakeDelivery())
    assert invoked == invocations_before, "recovery replayed a dispatched Tool"
    history = await base.load_recovery("s")

    started_steps = [
        (e.turn, e.step)
        for e in history
        if e.event_type == EventType.STEP_START
    ]
    ended_steps = [
        (e.turn, e.step) for e in history if e.event_type == EventType.STEP_END
    ]
    assert sorted(started_steps) == sorted(ended_steps)
    started_turns = {
        e.turn for e in history if e.event_type == EventType.TURN_START
    }
    ended_turns = {
        e.turn for e in history if e.event_type == EventType.TURN_END
    }
    assert started_turns == ended_turns
    assert repair_events(history).events == ()

    pending = pending_approval(history)
    if pending is not None:
        ops = {item.operation_id for item in pending.items}
        assert not any(
            e.event_type == EventType.TOOL_CALL
            and e.payload.get("operation_id") in ops
            for e in history
        ), "approval deadlocked after recovery"

    shape = [
        (e.event_type.value, e.turn, e.step, e.payload.get("status"))
        for e in history
    ]
    if isinstance(base, SQLiteEventStore):
        base.close()
    return status, error_type, recovery.interrupted_turns, shape


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "point",
    [("store", k, after) for k in (1, 3, 5, 7, 9) for after in (False, True)]
    + [
        ("tool", 1, False),
        ("tool", 1, True),
        ("delivery", 1, False),
        ("delivery", 1, True),
    ],
)
async def test_crash_at_any_boundary_preserves_store_parity_and_fixpoint(
    point, tmp_path
) -> None:
    seed = point[1] + (10 if point[2] else 0)
    memory = await _run_with_crash("memory", seed, point, tmp_path / "m")
    sqlite = await _run_with_crash("sqlite", seed, point, tmp_path / "s")
    assert memory == sqlite


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(12))
async def test_caller_cancellation_cleans_up_active_session(seed: int) -> None:
    rng = random.Random(seed)
    invoked: list[str] = []
    tools = _scenario_tools(rng, invoked)
    gate = asyncio.Event()

    async def slow(request, *, attempt, cancel):
        await gate.wait()
        return ModelResponse(content="late")

    store = InMemoryEventStore()
    loop = AgentLoop()
    task = asyncio.create_task(
        loop.run(context(store, FakeProvider([slow]), tools, FakeDelivery()))
    )
    await asyncio.sleep(0.01)
    if seed % 2:
        await loop.steer("s", "extra", input_id="steer")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert loop._active == {}
    recovered = await loop.recover("s", store, FakeDelivery())
    assert recovered.interrupted_turns == (1,)
    assert repair_events(await store.load_recovery("s")).events == ()
