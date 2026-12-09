from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from helpers import FakeDelivery, FakeProvider, config, context

from nextloop import (
    AgentLoop,
    ApprovalPolicy,
    Completed,
    Event,
    EventType,
    FinishReason,
    InMemoryEventStore,
    InvariantViolation,
    LoopConfig,
    Message,
    ModelResponse,
    NewEvent,
    SQLiteEventStore,
    SurfaceOp,
    ToolCall,
    ToolEffect,
    ToolExecutionMode,
    ToolRegistry,
    ToolSpec,
    TraceProjector,
    UncertainHanging,
)
from nextloop.adapters.memory import InMemoryEventStore as MemoryStore
from nextloop.driver import SessionActor, SessionExecution
from nextloop.events.approval import pending_approval
from nextloop.events.codec import message_to_data, verify_idempotent_append
from nextloop.testing import FaultInjectingEventStore, InjectedCrash


def _approval_pair(invoked):
    tools = ToolRegistry()
    for name in ("write_a", "write_b"):
        tools.register(
            ToolSpec(
                name,
                f"Run {name}",
                {"type": "object"},
                approval=ApprovalPolicy("v1"),
            ),
            lambda arguments, ctx, name=name: (
                invoked.append(name) or Completed(name)
            ),
        )
    return tools


@pytest.mark.asyncio
async def test_partial_approval_batch_crash_recovers_without_deadlock():
    invoked = []
    tools = _approval_pair(invoked)
    base = InMemoryEventStore()
    loop = AgentLoop()
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=(
                    ToolCall("c1", "write_a", "{}"),
                    ToolCall("c2", "write_b", "{}"),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            ),
            ModelResponse(content="done"),
        ]
    )
    pending = await loop.run(context(base, provider, tools, FakeDelivery()))
    assert pending.status == "approval_pending"
    request = pending_approval(await base.load_recovery("s"))
    assert request is not None
    decisions = {item.operation_id: True for item in request.items}
    crashing = FaultInjectingEventStore(base, fail_at=3, after_commit=True)

    with pytest.raises(InjectedCrash):
        await loop.resume(
            context(crashing, provider, tools, FakeDelivery()),
            decisions=decisions,
        )

    recovered = await loop.recover("s", base, FakeDelivery())
    assert recovered.interrupted_turns == (2,)
    history = await base.load_recovery("s")
    assert pending_approval(history) is None
    results = [e for e in history if e.event_type == EventType.TOOL_RESULT]
    assert len(results) == 2
    assert results[0].payload["outcome"]["kind"] == "uncertain_hanging"
    assert results[1].payload["outcome"]["kind"] == "skipped"
    assert all(e.payload.get("origin_kind") == "approval" for e in results)

    outcome = await loop.run(
        context(
            base,
            FakeProvider([ModelResponse(content="after")]),
            tools,
            FakeDelivery(),
        )
    )
    assert outcome.status == "succeeded"
    assert invoked == []


@pytest.mark.asyncio
async def test_approval_grant_crash_before_dispatch_still_allows_resume():
    invoked = []
    tools = _approval_pair(invoked)
    base = InMemoryEventStore()
    loop = AgentLoop()
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=(
                    ToolCall("c1", "write_a", "{}"),
                    ToolCall("c2", "write_b", "{}"),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            ),
            ModelResponse(content="done"),
        ]
    )
    await loop.run(context(base, provider, tools, FakeDelivery()))
    request = pending_approval(await base.load_recovery("s"))
    assert request is not None
    decisions = {item.operation_id: True for item in request.items}
    crashing = FaultInjectingEventStore(base, fail_at=2, after_commit=True)
    with pytest.raises(InjectedCrash):
        await loop.resume(
            context(crashing, provider, tools, FakeDelivery()),
            decisions=decisions,
        )
    await loop.recover("s", base, FakeDelivery())
    resumed = await loop.resume(
        context(base, provider, tools, FakeDelivery()), decisions=decisions
    )
    assert resumed.status == "succeeded"
    assert sorted(invoked) == ["write_a", "write_b"]


@pytest.mark.asyncio
async def test_shared_resource_lock_held_until_last_holder_reconciles():
    tools = ToolRegistry()
    outcomes = {
        "sync_a": UncertainHanging("lost", resource_locks=("workspace",)),
        "sync_b": UncertainHanging("lost", resource_locks=("workspace",)),
    }
    for name in ("sync_a", "sync_b"):
        tools.register(
            ToolSpec(
                name,
                name,
                {"type": "object"},
                mode=ToolExecutionMode.PARALLEL,
                effect=ToolEffect.IDEMPOTENT,
                resources=("workspace",),
            ),
            lambda arguments, ctx, name=name: outcomes[name],
        )
    store = InMemoryEventStore()
    loop = AgentLoop()
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=(
                    ToolCall("c1", "sync_a", "{}"),
                    ToolCall("c2", "sync_b", "{}"),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        ]
    )
    blocked = await loop.run(context(store, provider, tools, FakeDelivery()))
    assert blocked.status == "blocked"
    history = await store.load_recovery("s")
    op_ids = [
        e.payload["operation_id"]
        for e in history
        if e.event_type == EventType.TOOL_CALL
    ]
    assert await loop.resource_locks("s", store) == frozenset({"workspace"})

    outcomes["sync_a"] = Completed("ok")
    outcomes["sync_b"] = Completed("ok")
    await loop.retry_operation(
        context(store, provider, tools, FakeDelivery()), op_ids[0]
    )
    assert await loop.resource_locks("s", store) == frozenset({"workspace"})

    await loop.retry_operation(
        context(store, provider, tools, FakeDelivery()), op_ids[1]
    )
    assert await loop.resource_locks("s", store) == frozenset()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_parallel_tools": -1},
        {"max_parallel_tools": 0},
        {"max_parallel_tools": True},
        {"context_window": 0},
        {"tool_result_bytes": 0},
        {"tool_result_full_max_bytes": 128},
        {"max_steps": -1},
    ],
)
def test_loop_config_rejects_invalid_values_eagerly(kwargs):
    with pytest.raises(ValueError):
        LoopConfig(system_prompt="s", **kwargs)


@pytest.mark.asyncio
async def test_store_duplicate_event_id_at_tail_raises_invariant_violation(
    tmp_path,
):
    for store in (
        InMemoryEventStore(),
        SQLiteEventStore(tmp_path / "events.db"),
    ):
        epoch, _, _ = await store.attach_writer("s")
        first = NewEvent(
            EventType.TURN_START, turn=1, step=0, event_id="evt_dup"
        )
        await store.append("s", epoch, 1, [first])
        conflicting = NewEvent(
            EventType.TURN_END, turn=1, step=0, event_id="evt_dup"
        )
        with pytest.raises(InvariantViolation):
            await store.append("s", epoch, 2, [conflicting])
        if isinstance(store, SQLiteEventStore):
            store.close()


@pytest.mark.asyncio
async def test_session_execution_idempotent_retry_does_not_rewind_seq():
    class ReplayingStore(MemoryStore):
        async def append(self, session_id, writer_epoch, expected_seq, events):
            if expected_seq == 6 and events[0].event_id == "e1":
                return verify_idempotent_append(
                    await self.load_recovery(session_id), events
                )
            return await super().append(
                session_id, writer_epoch, expected_seq, events
            )

    store = ReplayingStore()
    epoch, _, _ = await store.attach_writer("s")
    drafts = [
        NewEvent(EventType.TURN_START, turn=1, step=0, event_id=f"e{i}")
        for i in range(1, 6)
    ]
    await store.append("s", epoch, 1, drafts)
    ctx = context(store, FakeProvider([]), ToolRegistry(), FakeDelivery())
    execution = SessionExecution(
        context=ctx, actor=SessionActor(), writer_epoch=epoch, seq=5, turn=1
    )
    old = verify_idempotent_append(await store.load_recovery("s"), drafts[:2])
    assert old[-1].seq == 2
    await execution.append_locked(drafts[:2])
    assert execution.seq == 5


def test_trace_projector_seed_skips_already_folded_events():
    def ev(seq, event_type, payload=None, surface_op=SurfaceOp.NONE):
        return Event(
            session_id="s",
            seq=seq,
            turn=1,
            step=1,
            attempt=0,
            writer_epoch=1,
            event_id=f"e{seq}",
            event_type=event_type,
            surface_op=surface_op,
            payload=payload or {},
            occurred_at="2026-01-01T00:00:00+00:00",
        )

    store_events = [
        ev(1, EventType.TURN_START),
        ev(2, EventType.STEP_START),
        ev(
            3,
            EventType.USER_MESSAGE,
            {"message": message_to_data(Message(role="user", content="hi"))},
            SurfaceOp.APPEND,
        ),
        ev(4, EventType.STEP_END),
        ev(5, EventType.TURN_END, {"status": "succeeded"}),
    ]
    fresh = TraceProjector()
    fresh.seed(store_events[:3])
    reseeded = TraceProjector()
    reseeded.seed(store_events[:2])
    reseeded.seed(store_events[:3])
    assert reseeded._sessions["s"] == fresh._sessions["s"]
    assert reseeded.feed(store_events[3:]) == fresh.feed(store_events[3:])


@pytest.mark.asyncio
async def test_post_compaction_capacity_check_counts_inflight_steer():
    store = InMemoryEventStore()
    loop = AgentLoop()
    tools = ToolRegistry()

    async def respond(request, *, attempt, cancel):
        if request.messages[-1].content == "compact":
            accepted = await loop.steer("s", "z" * 400, input_id="steer-big")
            assert accepted
            return ModelResponse(content="short summary")
        return ModelResponse(content="should not reach model over capacity")

    provider = FakeProvider([respond])
    cfg = config(
        compaction_prompt="compact",
        context_window=160,
        output_reserve=20,
    )
    outcome = await loop.run(
        context(
            store,
            provider,
            tools,
            FakeDelivery(),
            config=cfg,
            initial_input="y" * 600,
        )
    )
    assert outcome.status == "failed"
    assert (
        outcome.error == "Request still exceeds capacity after one compaction"
    )


@pytest.mark.asyncio
async def test_approval_expiry_checked_inside_atomic_attach():
    class SlowAttachStore(InMemoryEventStore):
        async def attach_writer_checked(
            self, session_id, check, *, initial_events=()
        ):
            request = pending_approval(await self.load_recovery(session_id))
            assert request is not None
            past = datetime.now(UTC) - timedelta(seconds=1)
            events = [
                replace(
                    e, payload={**e.payload, "expires_at": past.isoformat()}
                )
                if e.event_type == EventType.APPROVAL_REQUESTED
                else e
                for e in await self.load_recovery(session_id)
            ]
            self._events[session_id] = events
            self._event_ids[session_id] = {e.event_id: e for e in events}
            return await super().attach_writer_checked(
                session_id, check, initial_events=initial_events
            )

    invoked = []
    tools = ToolRegistry()
    tools.register(
        ToolSpec(
            "write",
            "write",
            {"type": "object"},
            approval=ApprovalPolicy("v1", expires_after_seconds=60),
        ),
        lambda arguments, ctx: invoked.append(1) or Completed("ok"),
    )
    store = SlowAttachStore()
    loop = AgentLoop()
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=(ToolCall("c1", "write", json.dumps({})),),
                finish_reason=FinishReason.TOOL_CALLS,
            ),
            ModelResponse(content="done"),
        ]
    )
    await loop.run(context(store, provider, tools, FakeDelivery()))
    request = pending_approval(await store.load_recovery("s"))
    assert request is not None
    await loop.resume(
        context(store, provider, tools, FakeDelivery()),
        decisions={item.operation_id: True for item in request.items},
    )
    assert invoked == []
    rejected = [
        e
        for e in await store.load_recovery("s")
        if e.event_type == EventType.APPROVAL_REJECTED
    ]
    assert len(rejected) == 1
    assert rejected[0].payload.get("cause") == "approval_expired"
