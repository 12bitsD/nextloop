from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from helpers import FakeDelivery, FakeProvider, call, config, context, registry
from test_compaction_minimax import tool_pair, user_event

from nextloop import (
    AgentLoop,
    CandidateRequest,
    Completed,
    Event,
    EventType,
    FinishReason,
    LoopConfig,
    ModelResponse,
    SQLiteEventStore,
    SurfaceOp,
    TurnStatus,
)
from nextloop.events.project import (
    ProjectionState,
    _require_paired_tool_intents,
    effective_fold_watermarks,
    project_events,
    retained_tail_projection_bytes,
    select_compaction_cut,
    soft_capacity_reason,
)
from nextloop.execute.result_read import _read_handler
from nextloop.execute.tools import ToolContext


def test_soft_min_tokens_floor_protects_small_windows() -> None:
    small = config(
        context_window=32_768,
        compaction_soft_ratio=0.60,
        compaction_soft_min_tokens=96_000,
    )
    # 20k tokens > 60% of 32k (19.6k), but below the 70% floor (22.9k).
    assert soft_capacity_reason(20_000 * 4, small) is None
    assert (
        soft_capacity_reason(23_000 * 4, small) == "input_soft_threshold"
    )

    large = config(
        context_window=970_000,
        compaction_soft_ratio=0.60,
        compaction_soft_min_tokens=96_000,
    )
    assert soft_capacity_reason(570_000 * 4, large) is None
    assert (
        soft_capacity_reason(590_000 * 4, large) == "input_soft_threshold"
    )

    no_floor = config(
        context_window=32_768,
        compaction_soft_ratio=0.60,
        compaction_soft_min_tokens=0,
    )
    assert (
        soft_capacity_reason(20_000 * 4, no_floor) == "input_soft_threshold"
    )
    assert LoopConfig(system_prompt="s").compaction_soft_min_tokens == 96_000


def _build_turn_surface(
    turns: int, result_size: int
) -> list[Event]:
    events: list[Event] = []
    seq = 1
    for turn in range(1, turns + 1):
        events.append(user_event(seq, turn, f"question {turn}"))
        a, r = tool_pair(seq + 1, turn, 1, f"t{turn}-" + "z" * result_size)
        events.extend((a, r))
        seq += 3
    return events


def _prefix_canonical(
    events: list[Event],
    at_turn: int,
    upto_turn: int,
    cfg: LoopConfig,
) -> bytes:
    req = project_events(
        events, session_id="s", turn=at_turn, step=1, config=cfg, tools=()
    ).request
    stop = next(
        i
        for i, m in enumerate(req.messages)
        if m.role == "user" and m.content == f"question {upto_turn + 1}"
    )
    head = CandidateRequest("s", at_turn, 1, req.messages[:stop], ())
    return head.canonical_bytes()


def test_fold_hysteresis_holds_prefix_until_savings_threshold() -> None:
    events = _build_turn_surface(16, 6_000)
    cfg = config(
        tool_result_fold_bytes=4_000,
        tool_result_fold_keep_turns=2,
        tool_result_fold_interval_turns=4,
        tool_result_fold_min_savings_bytes=24_576,
    )
    state = ProjectionState(session_id="s", config=cfg, tools=())
    state.seed(events)
    for turn in range(1, 17):
        inc = state.project(turn=turn, step=1)
        full = project_events(
            events, session_id="s", turn=turn, step=1, config=cfg, tools=()
        )
        assert inc.request.canonical_bytes() == full.request.canonical_bytes()

    # Checkpoint 1 (turns 5..8): turns 1..2 = ~12KB < 24,576 -> hold watermark.
    assert effective_fold_watermarks(events, 5, 1, cfg)[0] == -1
    assert effective_fold_watermarks(events, 8, 1, cfg)[0] == -1
    base_prefix = _prefix_canonical(events, 4, 4, cfg)
    for turn in range(5, 9):
        assert _prefix_canonical(events, turn, 4, cfg) == base_prefix

    # Checkpoint 2 (turns 9..12): turns 1..6 = ~36KB >= 24,576 -> advance to 7.
    assert effective_fold_watermarks(events, 9, 1, cfg)[0] == 7
    checkpoint2 = _prefix_canonical(events, 9, 12, cfg)
    assert len(_prefix_canonical(events, 9, 4, cfg)) < len(base_prefix) // 2
    for turn in range(10, 13):
        assert _prefix_canonical(events, turn, 12, cfg) == checkpoint2

    # Checkpoint 3 (turns 13..16): turns 7..10 = ~24KB < 24,576 -> hold at 7!
    # Prefix between adjacent checkpoints 2 and 3 must be 100% identical.
    assert effective_fold_watermarks(events, 13, 1, cfg)[0] == 7
    assert effective_fold_watermarks(events, 16, 1, cfg)[0] == 7
    assert _prefix_canonical(events, 13, 12, cfg) == checkpoint2
    assert _prefix_canonical(events, 16, 12, cfg) == checkpoint2


def test_fold_hysteresis_zero_rewrites_without_large_outputs() -> None:
    events = _build_turn_surface(14, 300)
    cfg = config(
        tool_result_fold_bytes=4_000,
        tool_result_fold_min_savings_bytes=24_576,
    )
    state = ProjectionState(session_id="s", config=cfg, tools=())
    state.seed(events)
    assert state._fold_state is None
    first = _prefix_canonical(events, 1, 10, cfg)
    for turn in (5, 9, 13, 14):
        assert effective_fold_watermarks(events, turn, 1, cfg)[0] == -1
        assert _prefix_canonical(events, turn, 10, cfg) == first
        state.project(turn=turn, step=1)
        assert state._fold_state == (-1, -8, 0, 0, 0)
    assert all(
        not m.content.startswith("[Folded tool result:")
        for m in state.project(turn=14, step=1).request.messages
    )


@pytest.mark.asyncio
async def test_partial_compaction_bounds_multi_turn_retained_tail(
    tmp_path: Path,
) -> None:
    path = str(tmp_path / "sess_multi.db")
    store = SQLiteEventStore(path)
    cfg = config(
        compaction_soft_ratio=0.5,
        compaction_soft_min_tokens=0,
        compaction_keep_recent_turns=2,
        compaction_keep_recent_steps=8,
        compaction_ledger_enabled=True,
        compaction_graceful_fallback=True,
        compaction_max_retained_bytes=131_072,
        tool_result_fold_bytes=0,
        tool_result_bytes=150_000,
        tool_result_full_max_bytes=200_000,
        context_window=360_000,
        output_reserve=1_000,
    )
    tools = registry(
        read_handler=lambda arguments, ctx: Completed("D" * 140_000)
    )
    from dataclasses import replace

    setup_cfg = replace(cfg, compaction_soft_ratio=0.0)
    loop = AgentLoop()
    for turn in range(1, 7):
        out = await loop.run(
            context(
                store,
                FakeProvider(
                    [
                        ModelResponse(
                            tool_calls=(call(),),
                            finish_reason=FinishReason.TOOL_CALLS,
                        ),
                        ModelResponse(
                            content=f"assistant text turn {turn} " + "a" * 500
                        ),
                    ]
                ),
                tools,
                FakeDelivery(),
                config=setup_cfg,
                initial_input=f"user text turn {turn}",
            )
        )
        assert out.status == TurnStatus.SUCCEEDED

    provider7 = FakeProvider(
        [
            ModelResponse(
                content=(
                    "[Constraint ledger]\n- keep constraints\n"
                    "[Task summary]\nearly turns 1..4"
                )
            ),
            ModelResponse(content="done turn 7"),
        ]
    )
    out7 = await loop.run(
        context(
            store,
            provider7,
            tools,
            FakeDelivery(),
            config=cfg,
            initial_input="user text turn 7",
        )
    )
    assert out7.status == TurnStatus.SUCCEEDED
    surface = list(await store.load_surface("s"))
    epoch = surface[0]
    assert epoch.surface_op == SurfaceOp.EPOCH
    assert "retained_from_seq" in epoch.payload
    assert epoch.payload.get("fold_before_seq", 0) > 0
    tail = [e for e in surface[1:] if e.surface_op != SurfaceOp.EPOCH]
    tail_bytes = retained_tail_projection_bytes(
        tail,
        turn=7,
        step=1,
        config=cfg,
        fold_before_seq=epoch.payload["fold_before_seq"],
        fold_keep_steps=epoch.payload.get("fold_keep_steps"),
    )
    assert 0 < tail_bytes <= 131_072

    final_msgs = provider7.requests[-1].messages
    contents = [m.content for m in final_msgs]
    for expected in (
        "user text turn 5",
        "assistant text turn 5",
        "user text turn 6",
        "assistant text turn 6",
        "user text turn 7",
    ):
        assert any(expected in c for c in contents)
    folded = [
        m
        for m in final_msgs
        if m.content.startswith("[Folded tool result:")
    ]
    assert len(folded) == 2
    target_id = next(
        e.event_id for e in tail if e.event_type == EventType.TOOL_RESULT
    )
    page = await _read_handler(store)(
        {"event_id": target_id, "offset": 0, "limit": 4096},
        ToolContext(session_id="s", turn=7, step=1, cancel=asyncio.Event()),
    )
    assert isinstance(page, Completed)
    assert "DDDD" in page.content
    store.close()

    reopened = SQLiteEventStore(path)
    disk_surface = await reopened.load_surface("s")
    assert [e.event_id for e in disk_surface] == [e.event_id for e in surface]
    disk_proj = project_events(
        disk_surface, session_id="s", turn=8, step=1, config=cfg, tools=()
    )
    state = ProjectionState(session_id="s", config=cfg, tools=())
    state.seed(surface)
    assert (
        state.project(turn=8, step=1).request.canonical_bytes()
        == disk_proj.request.canonical_bytes()
    )
    reopened.close()


@pytest.mark.asyncio
async def test_single_turn_huge_tools_retained_tail_stays_within_budget(
    tmp_path: Path,
) -> None:
    path = str(tmp_path / "sess_single.db")
    store = SQLiteEventStore(path)
    cfg = config(
        compaction_soft_ratio=0.4,
        compaction_soft_min_tokens=0,
        compaction_keep_recent_turns=2,
        compaction_keep_recent_steps=8,
        compaction_graceful_fallback=True,
        compaction_max_retained_bytes=131_072,
        tool_result_fold_bytes=0,
        context_window=200_000,
        output_reserve=1_000,
    )
    # 22 steps * 30KB = ~660KB in ONE turn; retained 8 steps alone = 240KB.
    tools = registry(
        read_handler=lambda arguments, ctx: Completed("S" * 30_000)
    )
    calls_made = 0

    def respond(request, *, attempt, cancel):
        nonlocal calls_made
        if "compact" in request.messages[-1].content:
            return ModelResponse(content="early steps summarized")
        if calls_made >= 22:
            return ModelResponse(content="single turn finished")
        calls_made += 1
        return ModelResponse(
            tool_calls=(call(),), finish_reason=FinishReason.TOOL_CALLS
        )

    provider = FakeProvider([respond for _ in range(60)])
    out = await AgentLoop().run(
        context(
            store,
            provider,
            tools,
            FakeDelivery(),
            config=replace_compaction_prompt(cfg),
            initial_input="run 22 big reads",
        )
    )
    assert out.status == TurnStatus.SUCCEEDED
    surface = list(await store.load_surface("s"))
    epochs = [e for e in surface if e.surface_op == SurfaceOp.EPOCH]
    assert epochs
    epoch = epochs[0]
    assert "retained_from_seq" in epoch.payload
    tail = [
        e
        for e in surface
        if epoch.payload["retained_from_seq"] <= e.seq < epoch.seq
        and e.surface_op != SurfaceOp.EPOCH
    ]
    _require_paired_tool_intents(tail)
    tail_bytes = retained_tail_projection_bytes(
        tail,
        turn=1,
        step=epoch.step,
        config=cfg,
        fold_before_seq=epoch.payload.get("fold_before_seq", 0),
        fold_keep_steps=epoch.payload.get("fold_keep_steps"),
    )
    assert 0 < tail_bytes <= 131_072
    compact_idx = next(
        i
        for i, r in enumerate(provider.requests)
        if r.messages[-1].content == "compact"
    )
    after_req = provider.requests[compact_idx + 1]
    from nextloop.contracts import canonical_json_bytes, canonical_message_data

    post_tail_bytes = sum(
        len(canonical_json_bytes(canonical_message_data(m)))
        for m in after_req.messages[2:]
    )
    assert 0 < post_tail_bytes <= 131_072
    store.close()

    reopened = SQLiteEventStore(path)
    disk_surface = await reopened.load_surface("s")
    assert [e.event_id for e in disk_surface] == [e.event_id for e in surface]
    reopened.close()


def replace_compaction_prompt(cfg: LoopConfig) -> LoopConfig:
    from dataclasses import replace

    return replace(cfg, compaction_prompt="compact")


def test_select_cut_still_pairs_when_planning_not_needed() -> None:
    events = _build_turn_surface(5, 500)
    cut = select_compaction_cut(events, 5, 2, 8)
    assert cut == 6


def test_plan_partial_compaction_advances_cut_when_tail_text_exceeds_cap(
) -> None:
    from nextloop.events.project import plan_partial_compaction

    events: list[Event] = []
    seq = 1
    for turn in range(1, 6):
        events.append(
            user_event(
                seq,
                turn,
                f"turn {turn} " + "u" * (55_000 if turn >= 3 else 100),
            )
        )
        a, r = tool_pair(seq + 1, turn, 1, "ok")
        events.extend((a, r))
        seq += 3
    cfg = config(
        compaction_keep_recent_turns=2,
        compaction_max_retained_bytes=131_072,
    )
    # Initial cut keeps turns 3, 4, 5 (~165KB > 131,072); 2 turns fit.
    initial_cut = select_compaction_cut(events, 5, 2, 8)
    assert initial_cut == 6
    new_cut, _, _ = plan_partial_compaction(
        events, initial_cut, turn=5, step=1, config=cfg
    )
    assert new_cut > initial_cut
    kept_turns = {
        e.turn
        for e in events
        if e.seq > new_cut and e.event_type == EventType.USER_MESSAGE
    }
    assert kept_turns == {4, 5}
