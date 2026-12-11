from __future__ import annotations

import pytest
from helpers import FakeDelivery, FakeProvider, call, config, context, registry
from test_compaction_minimax import tool_pair, user_event

from nextloop import (
    AgentLoop,
    Completed,
    Event,
    EventType,
    FinishReason,
    InMemoryEventStore,
    ModelResponse,
    SurfaceOp,
    ToolRegistry,
    ToolSpec,
    TurnStatus,
)
from nextloop.events.project import (
    _FALLBACK_NOTE,
    deterministic_compaction_events,
    project_events,
)


@pytest.mark.asyncio
async def test_turn1_hard_fallback_preserves_user_question() -> None:
    question = "请分析这个关键问题 " + "x" * 6200
    provider = FakeProvider(
        [ModelResponse(content=""), ModelResponse(content="已收到问题")]
    )
    outcome = await AgentLoop().run(
        context(
            InMemoryEventStore(),
            provider,
            registry(),
            FakeDelivery(),
            initial_input=question,
            config=config(
                context_window=2000,
                output_reserve=200,
                compaction_graceful_fallback=True,
            ),
        )
    )
    assert outcome.status == TurnStatus.SUCCEEDED
    final_messages = provider.requests[-1].messages
    assert any(
        m.role == "user" and m.content == question for m in final_messages
    )


@pytest.mark.asyncio
async def test_hard_fallback_keeps_current_turn_user_messages() -> None:
    store = InMemoryEventStore()
    loop = AgentLoop()
    tools = registry(read_handler=lambda a, c: Completed("T" * 4000))
    cfg = config(
        context_window=5_000,
        output_reserve=400,
        compaction_graceful_fallback=True,
        tool_result_fold_bytes=0,
    )
    for turn in range(1, 4):
        out = await loop.run(
            context(
                store,
                FakeProvider(
                    [
                        ModelResponse(
                            tool_calls=(call(),),
                            finish_reason=FinishReason.TOOL_CALLS,
                        ),
                        ModelResponse(content=f"ans {turn}"),
                    ]
                ),
                tools,
                FakeDelivery(),
                config=cfg,
                initial_input=f"question {turn}",
            )
        )
        assert out.status == TurnStatus.SUCCEEDED

    current_question = "第四轮原始问题 " + "q" * 3000
    provider4 = FakeProvider(
        [ModelResponse(content="   "), ModelResponse(content="ok 4")]
    )
    out4 = await loop.run(
        context(
            store,
            provider4,
            tools,
            FakeDelivery(),
            config=cfg,
            initial_input=current_question,
        )
    )
    assert out4.status == TurnStatus.SUCCEEDED
    surface = await store.load_surface("s")
    projected = project_events(
        surface, session_id="s", turn=5, step=1, config=cfg, tools=()
    ).request.messages
    assert any(m.content == current_question for m in projected)


@pytest.mark.asyncio
async def test_soft_compaction_skips_small_head_hysteresis() -> None:
    # Each tool step is 3KB; retained 8 steps = 24KB > soft line (20KB).
    # Min head bytes = 10000 * 0.15 * 4 = 6000B (2 steps), so after a
    # compaction the next step only adds ~3KB of head and must NOT compact.
    cfg = config(
        compaction_soft_ratio=0.5,
        compaction_soft_min_tokens=0,
        compaction_keep_recent_turns=2,
        compaction_keep_recent_steps=8,
        compaction_graceful_fallback=True,
        context_window=10_000,
        output_reserve=500,
    )
    tools = registry(read_handler=lambda a, c: Completed("S" * 3000))
    steps_run = 0
    compact_steps: list[int] = []

    def respond(request, *, attempt, cancel):
        nonlocal steps_run
        if request.messages[-1].content == "compact":
            compact_steps.append(request.step)
            return ModelResponse(content="short head summary")
        if steps_run >= 25:
            return ModelResponse(content="done")
        steps_run += 1
        return ModelResponse(
            tool_calls=(call(),), finish_reason=FinishReason.TOOL_CALLS
        )

    out = await AgentLoop().run(
        context(
            InMemoryEventStore(),
            FakeProvider([respond for _ in range(80)]),
            tools,
            FakeDelivery(),
            config=config(
                **{**cfg.__dict__, "compaction_prompt": "compact"}
            ),
            initial_input="go",
        )
    )
    assert out.status == TurnStatus.SUCCEEDED
    assert len(compact_steps) >= 2
    gaps = [
        b - a
        for a, b in zip(compact_steps, compact_steps[1:], strict=False)
    ]
    assert all(gap >= 2 for gap in gaps), compact_steps


def test_emergency_fallback_folds_errors_and_dedups_note() -> None:
    events = [user_event(1, 1, "first question")]
    a1, r1 = tool_pair(2, 1, 1, "E" * 8000, is_error=True)
    events.extend((a1, r1))
    first = deterministic_compaction_events(
        events, turn=2, step=1, config=config()
    )
    assert first[0].payload["emergency_fold"] is True
    assert first[0].payload["retained_from_seq"] == 1

    # Second deterministic fallback must reuse the existing note verbatim.
    epoch1 = Event(
        session_id="s",
        seq=10,
        turn=2,
        step=1,
        attempt=0,
        writer_epoch=1,
        event_id="ep1",
        event_type=EventType.COMPACTION,
        surface_op=SurfaceOp.EPOCH,
        payload=first[0].payload,
        occurred_at="now",
    )
    second = deterministic_compaction_events(
        [epoch1, *events], turn=3, step=1, config=config()
    )
    summary2 = str(second[0].payload["summary"])
    assert summary2.count(_FALLBACK_NOTE) == 1

    # Error >1KB in an older turn folds under emergency_fold; approval exempt.

    a_app, r_app = tool_pair(4, 2, 1, "A" * 8000, origin_kind="approval")
    projected = project_events(
        [epoch1, a1, r1, a_app, r_app, user_event(6, 3, "hi")],
        session_id="s",
        turn=3,
        step=1,
        config=config(),
        tools=(),
    ).request.messages
    tool_contents = [m.content for m in projected if m.role == "tool"]
    assert any(
        c.startswith("[Folded tool result:") and "event_id=evt_3" in c
        for c in tool_contents
    )
    assert any("A" * 8000 in c for c in tool_contents)


@pytest.mark.asyncio
async def test_emergency_fallback_recovers_oversized_error_history() -> None:
    store = InMemoryEventStore()
    loop = AgentLoop()
    tools = ToolRegistry()
    spec = ToolSpec("read", "read", {"type": "object"})
    tools.register(
        spec, lambda a, c: Completed("X" * 11_000, is_error=True)
    )
    cfg = config(
        context_window=16_000,
        output_reserve=500,
        compaction_graceful_fallback=True,
        tool_result_fold_bytes=0,
    )
    for turn in range(1, 5):
        out = await loop.run(
            context(
                store,
                FakeProvider(
                    [
                        ModelResponse(
                            tool_calls=(call(),),
                            finish_reason=FinishReason.TOOL_CALLS,
                        ),
                        ModelResponse(content=f"ans {turn}"),
                    ]
                ),
                tools,
                FakeDelivery(),
                config=cfg,
                initial_input=f"q{turn}",
            )
        )
        assert out.status == TurnStatus.SUCCEEDED

    q5 = "第五轮问题 " + "q" * 4000
    provider5 = FakeProvider(
        [ModelResponse(content=""), ModelResponse(content=" recovered ")]
    )
    out5 = await loop.run(
        context(
            store,
            provider5,
            tools,
            FakeDelivery(),
            config=cfg,
            initial_input=q5,
        )
    )
    assert out5.status == TurnStatus.SUCCEEDED
    final_msgs = provider5.requests[-1].messages
    assert any(m.content == q5 for m in final_msgs)
    folded = [
        m
        for m in final_msgs
        if m.role == "tool" and m.content.startswith("[Folded tool result:")
    ]
    assert len(folded) == 2
    assert not any("X" * 11_000 in m.content for m in final_msgs)
