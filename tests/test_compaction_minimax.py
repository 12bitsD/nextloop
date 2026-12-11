from __future__ import annotations

from pathlib import Path

import pytest
from helpers import FakeDelivery, FakeProvider, call, config, context, registry

from nextloop import (
    AgentLoop,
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
    ProviderError,
    SQLiteEventStore,
    SurfaceOp,
    ToolSpec,
    TurnStatus,
)
from nextloop.events.project import (
    ProjectionState,
    _require_paired_tool_intents,
    compaction_events,
    project_events,
    select_compaction_cut,
)
from nextloop.execute.result_read import _read_handler
from nextloop.execute.tools import ToolContext

NOW = "2026-01-01T00:00:00+00:00"


def improved_config(**kwargs: object) -> LoopConfig:
    base: dict[str, object] = {
        "compaction_soft_ratio": 0.55,
        "compaction_soft_min_tokens": 0,
        "compaction_keep_recent_turns": 2,
        "compaction_keep_recent_steps": 8,
        "compaction_ledger_enabled": True,
        "compaction_graceful_fallback": True,
        "compaction_max_retained_bytes": 0,
        "tool_result_fold_bytes": 4000,
        "tool_result_fold_keep_turns": 2,
        "tool_result_fold_interval_turns": 4,
        "tool_result_fold_keep_steps": 16,
        "tool_result_fold_min_savings_bytes": 0,
    }
    base.update(kwargs)
    return config(**base)  # type: ignore[arg-type]


def make_event(
    seq: int,
    event_type: EventType,
    *,
    turn: int,
    step: int,
    payload: dict[str, object],
    surface_op: SurfaceOp = SurfaceOp.APPEND,
    event_id: str | None = None,
) -> Event:
    return Event(
        session_id="s",
        seq=seq,
        turn=turn,
        step=step,
        attempt=1,
        writer_epoch=1,
        event_id=event_id or f"evt_{seq}",
        event_type=event_type,
        surface_op=surface_op,
        payload=payload,
        occurred_at=NOW,
    )


def user_event(seq: int, turn: int, text: str) -> Event:
    return make_event(
        seq,
        EventType.USER_MESSAGE,
        turn=turn,
        step=1,
        payload={
            "input_id": f"in_{turn}",
            "message": {"role": "user", "content": text},
        },
    )


def tool_pair(
    seq: int,
    turn: int,
    step: int,
    content: str,
    *,
    call_id: str | None = None,
    is_error: bool = False,
    origin_kind: str | None = None,
) -> tuple[Event, Event]:
    cid = call_id or f"call_{turn}_{step}_{seq}"
    op_id = f"op_{turn}_{step}_{seq}"
    prefix = "[tool error]\n" if is_error else ""
    assistant = make_event(
        seq,
        EventType.ASSISTANT_MESSAGE,
        turn=turn,
        step=step,
        payload={
            "message": {
                "role": "assistant",
                "content": f"thinking t{turn}s{step}",
                "tool_calls": [
                    {
                        "call_id": cid,
                        "name": "bash",
                        "arguments": "{}",
                        "operation_id": op_id,
                    }
                ],
            }
        },
    )
    payload: dict[str, object] = {
        "call_id": cid,
        "operation_id": op_id,
        "message": {
            "role": "tool",
            "content": prefix + content,
            "tool_call_id": cid,
            "name": "bash",
        },
        "outcome": {
            "kind": "completed",
            "content": content,
            "is_error": is_error,
        },
    }
    if origin_kind is not None:
        payload["origin_kind"] = origin_kind
    result = make_event(
        seq + 1,
        EventType.TOOL_RESULT,
        turn=turn,
        step=step,
        payload=payload,
    )
    return assistant, result


async def seed_session(
    store: InMemoryEventStore | SQLiteEventStore,
) -> list[Event]:
    epoch, _, _ = await store.attach_writer("s")
    big_body = "数据-output-" + ("x" * 6000)
    drafts: list[NewEvent] = []
    seq = 1
    for turn in range(1, 11):
        u = user_event(seq, turn, f"question {turn}")
        a, r = tool_pair(seq + 1, turn, 1, f"t{turn}-" + big_body)
        for ev in (u, a, r):
            drafts.append(
                NewEvent(
                    ev.event_type,
                    ev.turn,
                    ev.step,
                    surface_op=ev.surface_op,
                    payload=ev.payload,
                    event_id=ev.event_id,
                )
            )
        seq += 3
    committed = list(await store.append("s", epoch, 1, drafts))
    # Add approval-origin, small error, and huge error tool results in turn 2.
    extra: list[NewEvent] = []
    a_err, r_err = tool_pair(seq, 2, 2, "traceback failed", is_error=True)
    a_huge, r_huge = tool_pair(seq + 2, 2, 3, "E" * 40_000, is_error=True)
    a_app, r_app = tool_pair(
        seq + 4, 2, 4, "A" * 9000, origin_kind="approval"
    )
    for ev in (a_err, r_err, a_huge, r_huge, a_app, r_app):
        extra.append(
            NewEvent(
                ev.event_type,
                ev.turn,
                ev.step,
                surface_op=ev.surface_op,
                payload=ev.payload,
                event_id=ev.event_id,
            )
        )
    committed.extend(await store.append("s", epoch, seq, extra))
    return committed


@pytest.mark.asyncio
async def test_fold_checkpoint_prefix_stability_and_read_back() -> None:
    store = InMemoryEventStore()
    events = await seed_session(store)
    cfg = improved_config()
    tools = (ToolSpec("bash", "run", {"type": "object"}),)

    def prefix_bytes(turn: int, upto_turn: int) -> bytes:
        req = project_events(
            events,
            session_id="s",
            turn=turn,
            step=1,
            config=cfg,
            tools=tools,
        ).request
        stop = next(
            i
            for i, m in enumerate(req.messages)
            if m.role == "user" and m.content == f"question {upto_turn + 1}"
        )
        head = CandidateHead(req.messages[:stop], req.tools)
        return head.canonical()

    class CandidateHead:
        def __init__(
            self, messages: tuple[Message, ...], specs: tuple[ToolSpec, ...]
        ) -> None:
            from nextloop.contracts import CandidateRequest

            self._req = CandidateRequest("s", 1, 1, messages, specs)

        def canonical(self) -> bytes:
            return self._req.canonical_bytes()

    # Turns 5..8 share checkpoint 4 -> watermark 3: prefix up to turn 4
    # must be byte-for-byte identical (prefix-cache friendly).
    stable = [prefix_bytes(t, 4) for t in range(5, 9)]
    assert len(set(stable)) == 1
    before_fold = prefix_bytes(4, 4)
    assert len({prefix_bytes(t, 4) for t in range(1, 5)}) == 1
    assert len(stable[0]) < len(before_fold) * 0.65
    after_checkpoint = prefix_bytes(9, 4)
    assert len(after_checkpoint) < len(before_fold) // 3

    # Parity between stateless project_events and incremental ProjectionState.
    state = ProjectionState(session_id="s", config=cfg, tools=tools)
    state.seed(events)
    proj9 = project_events(
        events, session_id="s", turn=9, step=1, config=cfg, tools=tools
    )
    inc9 = state.project(turn=9, step=1)
    assert inc9.request.messages == proj9.request.messages
    assert inc9.request.canonical_bytes() == proj9.request.canonical_bytes()

    folded = [
        m
        for m in proj9.request.messages
        if m.role == "tool" and m.content.startswith("[Folded tool result:")
    ]
    assert len(folded) == 7  # turns 1..6 normal + turn 2 huge (>32KB) error
    sample = folded[0]
    assert sample.tool_call_id == "call_1_1_2"
    assert sample.name == "bash"
    assert 'call read_tool_result(event_id="evt_3", offset=0, limit=4096)' in (
        sample.content
    )
    assert "total_bytes=" in sample.content and "tool=bash" in sample.content

    # Error < 32KB and approval results must remain unfolded.
    contents = [m.content for m in proj9.request.messages if m.role == "tool"]
    assert any("traceback failed" in c for c in contents)
    assert any("A" * 9000 in c for c in contents)
    assert not any("E" * 40_000 in c for c in contents)

    # read_tool_result recovers the exact original outcome bytes by event_id.
    ctx = ToolContext(
        session_id="s",
        turn=9,
        step=1,
        cancel=__import__("asyncio").Event(),
    )
    page = await _read_handler(store)(
        {"event_id": "evt_3", "offset": 0, "limit": 8000}, ctx
    )
    assert isinstance(page, Completed)
    assert "t1-数据-output-" in page.content
    assert "total_bytes=" in page.content


@pytest.mark.asyncio
async def test_fold_step_checkpoint_within_single_long_turn() -> None:
    events: list[Event] = [user_event(1, 1, "long task")]
    seq = 2
    for step in range(1, 31):
        a, r = tool_pair(seq, 1, step, f"step{step}-" + "y" * 5000)
        events.extend((a, r))
        seq += 2
    cfg = improved_config()
    tools = (ToolSpec("bash", "run", {"type": "object"}),)

    def upto_step20(at_step: int) -> bytes:
        from nextloop.contracts import CandidateRequest

        proj = project_events(
            events,
            session_id="s",
            turn=1,
            step=at_step,
            config=cfg,
            tools=tools,
        )
        msgs = proj.request.messages[: 1 + 1 + 20 * 2]
        return CandidateRequest("s", 1, at_step, msgs, tools).canonical_bytes()

    assert len({upto_step20(s) for s in (25, 30, 48)}) == 1
    assert len(upto_step20(25)) < len(upto_step20(24)) // 2
    assert len(upto_step20(49)) < len(upto_step20(25)) // 2


@pytest.mark.asyncio
async def test_partial_compaction_parity_across_sqlite_reopen(
    tmp_path: Path,
) -> None:
    path = str(tmp_path / "partial.db")
    store = SQLiteEventStore(path)
    cfg = improved_config(
        compaction_soft_ratio=0.3,
        context_window=20_000,
        output_reserve=1_000,
        tool_result_fold_bytes=50_000,
    )
    tools = registry(
        read_handler=lambda arguments, ctx: Completed("R" * 9000)
    )
    loop = AgentLoop()
    for turn in range(1, 5):
        provider = FakeProvider(
            [
                ModelResponse(
                    tool_calls=(call(),), finish_reason=FinishReason.TOOL_CALLS
                ),
                ModelResponse(content=f"answer {turn} " + "a" * 3000),
            ]
        )
        outcome = await loop.run(
            context(
                store,
                provider,
                tools,
                FakeDelivery(),
                config=cfg,
                initial_input=f"user question {turn}",
            )
        )
        assert outcome.status == TurnStatus.SUCCEEDED

    provider5 = FakeProvider(
        [
            ModelResponse(content="[Task summary]\nCondensed turns 1 and 2"),
            ModelResponse(content="answer 5"),
        ]
    )
    outcome5 = await loop.run(
        context(
            store,
            provider5,
            tools,
            FakeDelivery(),
            config=cfg,
            initial_input="user question 5",
        )
    )
    assert outcome5.status == TurnStatus.SUCCEEDED
    compact_req, final_req = provider5.requests
    assert "question 1" not in compact_req.messages[-1].content
    rendered = [m.content for m in final_req.messages]
    assert any(
        c.startswith("[Task summary]\nCondensed turns 1 and 2")
        for c in rendered
    )
    for expected in (
        "user question 3",
        "answer 3",
        "user question 4",
        "answer 4",
        "user question 5",
    ):
        assert any(expected in c for c in rendered)
    assert not any("user question 1" in c for c in rendered)

    in_memory_surface = await store.load_surface("s")
    epoch_ev = in_memory_surface[0]
    assert epoch_ev.surface_op == SurfaceOp.EPOCH
    assert "retained_from_seq" in epoch_ev.payload
    store.close()

    reopened = SQLiteEventStore(path)
    reloaded_surface = await reopened.load_surface("s")
    assert [e.event_id for e in reloaded_surface] == [
        e.event_id for e in in_memory_surface
    ]
    mem_proj = project_events(
        in_memory_surface,
        session_id="s",
        turn=6,
        step=1,
        config=cfg,
        tools=tools.catalog(),
    )
    state = ProjectionState(
        session_id="s", config=cfg, tools=tools.catalog(), turn=6
    )
    state.seed(reloaded_surface)
    disk_proj = state.project(turn=6, step=1)
    assert disk_proj.request.messages == mem_proj.request.messages
    assert (
        disk_proj.request.canonical_bytes()
        == mem_proj.request.canonical_bytes()
    )
    reopened.close()


def test_select_compaction_cut_never_splits_tool_pairs() -> None:
    events: list[Event] = [user_event(1, 1, "turn 1")]
    # Turn 1 step 1: approval intent resolved in turn 2 step 1 (cross-turn).
    a1, r2 = tool_pair(2, 1, 1, "approved", call_id="c_approval")
    r2 = Event(
        session_id="s",
        seq=4,
        turn=2,
        step=1,
        attempt=1,
        writer_epoch=1,
        event_id="evt_4",
        event_type=EventType.TOOL_RESULT,
        surface_op=SurfaceOp.APPEND,
        payload={
            **r2.payload,
            "origin_turn": 1,
            "origin_step": 1,
            "origin_kind": "approval",
        },
        occurred_at=NOW,
    )
    u2 = user_event(3, 2, "turn 2")
    u3 = user_event(5, 3, "turn 3")
    a3, r3 = tool_pair(6, 3, 1, "normal")
    u4 = user_event(8, 4, "turn 4")
    events = [user_event(1, 1, "turn 1"), a1, u2, r2, u3, a3, r3, u4]
    cut = select_compaction_cut(
        events, current_turn=4, keep_recent_turns=2, keep_recent_steps=8
    )
    assert cut is None
    # Cutting between turn 1 and turn 2 (seq=2) would split a1/r2 and leave
    # an orphan tool result at the start of the tail.
    with pytest.raises(InvariantViolation):
        compaction_events(
            "sum", [user_event(1, 1, "turn 1"), a1], turn=4, step=1
        )
    with pytest.raises(InvariantViolation):
        compaction_events(
            "sum",
            events,
            turn=4,
            step=1,
            retained_from_seq=3,
        )

    # Normal multi-turn history without cross-turn intents splits cleanly.
    clean: list[Event] = []
    seq = 1
    for turn in range(1, 6):
        clean.append(user_event(seq, turn, f"turn {turn}"))
        a, r = tool_pair(seq + 1, turn, 1, "ok")
        clean.extend((a, r))
        seq += 3
    cut = select_compaction_cut(clean, 5, 2, 8)
    assert cut == 6
    head = [e for e in clean if e.seq <= cut]
    tail = [e for e in clean if e.seq > cut]
    _require_paired_tool_intents(head)
    _require_paired_tool_intents(tail)
    assert tail[0].event_type == EventType.USER_MESSAGE
    assert tail[0].turn == 3


@pytest.mark.asyncio
async def test_ledger_survives_three_compactions_without_model_drift() -> None:
    store = InMemoryEventStore()
    cfg = improved_config(
        compaction_soft_ratio=0.3,
        context_window=16_000,
        output_reserve=1_000,
        tool_result_fold_bytes=100_000,
    )
    tools = registry(
        read_handler=lambda arguments, ctx: Completed("B" * 7000)
    )
    loop = AgentLoop()
    compaction_prompts: list[str] = []
    responses = iter(
        [
            "[Constraint ledger]\n- Never push to remote\n- Keep API stable\n"
            "[Task summary]\nFirst summary",
            "Second summary without any ledger section",
            "[Task summary]\nThird summary only",
        ]
    )
    for turn in range(1, 12):
        initial = f"question {turn} " + "q" * 2500

        def respond(request, *, attempt, cancel, turn=turn):
            if (
                "Output exactly two sections in order:"
                in request.messages[-1].content
            ):
                compaction_prompts.append(request.messages[-1].content)
                return ModelResponse(content=next(responses))
            return ModelResponse(content=f"answer {turn} " + "z" * 2500)

        outcome = await loop.run(
            context(
                store,
                FakeProvider([respond, respond, respond]),
                tools,
                FakeDelivery(),
                config=cfg,
                initial_input=initial,
            )
        )
        assert outcome.status == TurnStatus.SUCCEEDED

    history = await store.load_recovery("s")
    epochs = [e for e in history if e.surface_op == SurfaceOp.EPOCH]
    assert len(epochs) >= 3
    for epoch in epochs[:3]:
        assert "Never push to remote" in epoch.payload["ledger"]
        assert "Keep API stable" in epoch.payload["ledger"]
    assert any(
        "Existing constraint ledger" in p and "Never push to remote" in p
        for p in compaction_prompts[1:]
    )
    surface = await store.load_surface("s")
    rendered = project_events(
        surface, session_id="s", turn=12, step=1, config=cfg, tools=()
    ).request.messages
    combined = "\n".join(m.content for m in rendered)
    assert "[Constraint ledger]\n- Never push to remote" in combined
    assert combined.index("[Constraint ledger]") < combined.index(
        "[Task summary]"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["empty", "error"])
async def test_graceful_fallback_soft_skips_and_hard_degrades(
    failure: str,
) -> None:
    # Soft-line failure skips compaction and keeps the turn alive.
    soft_store = InMemoryEventStore()
    soft_cfg = improved_config(
        compaction_soft_ratio=0.3,
        context_window=24_000,
        output_reserve=1_000,
        tool_result_fold_bytes=100_000,
    )
    loop = AgentLoop()
    tools = registry(read_handler=lambda arguments, ctx: Completed("S" * 6000))
    for turn in range(1, 5):
        out = await loop.run(
            context(
                soft_store,
                FakeProvider(
                    [ModelResponse(content=f"ans {turn} " + "a" * 3000)]
                ),
                tools,
                FakeDelivery(),
                config=soft_cfg,
                initial_input=f"ask {turn} " + "b" * 2000,
            )
        )
        assert out.status == TurnStatus.SUCCEEDED

    def soft_respond(request, *, attempt, cancel):
        if (
            "Output exactly two sections in order:"
            in request.messages[-1].content
        ):
            if failure == "empty":
                return ModelResponse(content="")
            raise ProviderError("summarizer down", retryable=False)
        return ModelResponse(content="turn 5 answer")

    soft_out = await loop.run(
        context(
            soft_store,
            FakeProvider([soft_respond]),
            tools,
            FakeDelivery(),
            config=soft_cfg,
            initial_input="ask 5",
        )
    )
    assert soft_out.status == TurnStatus.SUCCEEDED
    assert soft_out.content == "turn 5 answer"
    assert not any(
        e.surface_op == SurfaceOp.EPOCH
        for e in await soft_store.load_recovery("s")
    )

    # Hard-line failure deterministically truncates oldest head and succeeds.
    hard_store = InMemoryEventStore()
    hard_cfg = improved_config(
        compaction_soft_ratio=0.0,
        context_window=21_000,
        output_reserve=200,
        tool_result_fold_bytes=0,
    )
    hard_tools = registry(
        read_handler=lambda arguments, ctx: Completed("H" * 15_000)
    )
    for turn in range(1, 5):
        out = await loop.run(
            context(
                hard_store,
                FakeProvider(
                    [
                        ModelResponse(
                            tool_calls=(call(),),
                            finish_reason=FinishReason.TOOL_CALLS,
                        ),
                        ModelResponse(content=f"ok {turn}"),
                    ]
                ),
                hard_tools,
                FakeDelivery(),
                config=hard_cfg,
                initial_input=f"hard question {turn}",
            )
        )
        assert out.status == TurnStatus.SUCCEEDED

    def hard_respond(request, *, attempt, cancel):
        if (
            "Output exactly two sections in order:"
            in request.messages[-1].content
        ):
            if failure == "empty":
                return ModelResponse(content="   ")
            raise ProviderError("boom", retryable=False)
        return ModelResponse(content="survived hard compaction")

    hard_out = await loop.run(
        context(
            hard_store,
            FakeProvider([hard_respond, hard_respond]),
            hard_tools,
            FakeDelivery(),
            config=hard_cfg,
            initial_input="hard question 5 " + "x" * 3000,
        )
    )
    assert hard_out.status == TurnStatus.SUCCEEDED
    assert hard_out.content == "survived hard compaction"
    surface = await hard_store.load_surface("s")
    assert surface[0].surface_op == SurfaceOp.EPOCH
    assert "Deterministic fallback" in surface[0].payload["summary"]
    assert "retained_from_seq" in surface[0].payload


def test_default_loop_config_keeps_legacy_behavior() -> None:
    cfg = LoopConfig(system_prompt="sys")
    assert cfg.compaction_soft_ratio == 0.0
    assert cfg.compaction_keep_recent_turns == 0
    assert cfg.compaction_ledger_enabled is False
    assert cfg.compaction_graceful_fallback is False
    assert cfg.tool_result_fold_bytes == 0
    with pytest.raises(ValueError):
        LoopConfig(system_prompt="sys", compaction_soft_ratio=1.5)
    with pytest.raises(ValueError):
        LoopConfig(system_prompt="sys", compaction_keep_recent_turns=-1)
    with pytest.raises(ValueError):
        LoopConfig(
            system_prompt="sys",
            compaction_ledger_enabled="yes",  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
async def test_single_long_turn_step_compaction_keeps_recent_steps() -> None:
    store = InMemoryEventStore()
    cfg = improved_config(
        compaction_soft_ratio=0.3,
        context_window=12_000,
        output_reserve=500,
        compaction_keep_recent_steps=4,
        tool_result_fold_bytes=100_000,
    )
    tools = registry(read_handler=lambda arguments, ctx: Completed("L" * 2500))

    def respond(request, *, attempt, cancel):
        if (
            "Output exactly two sections in order:"
            in request.messages[-1].content
        ):
            return ModelResponse(content="[Task summary]\nSteps 1..5 folded")
        if len(request.messages) < 25 and not any(
            "Steps 1..5 folded" in m.content for m in request.messages
        ):
            return ModelResponse(
                tool_calls=(call(),), finish_reason=FinishReason.TOOL_CALLS
            )
        return ModelResponse(content="long turn done")

    provider = FakeProvider([respond for _ in range(30)])
    outcome = await AgentLoop().run(
        context(
            store,
            provider,
            tools,
            FakeDelivery(),
            config=cfg,
            initial_input="single long turn",
        )
    )
    assert outcome.status == TurnStatus.SUCCEEDED
    epochs = [
        e
        for e in await store.load_recovery("s")
        if e.surface_op == SurfaceOp.EPOCH
    ]
    assert epochs
    assert "retained_from_seq" in epochs[0].payload
    last_messages = provider.requests[-1].messages
    assert any(
        "[Task summary]\nSteps 1..5 folded" in m.content for m in last_messages
    )


@pytest.mark.asyncio
async def test_hard_still_over_capacity_folds_retained_tail(
    tmp_path: Path,
) -> None:
    path = str(tmp_path / "over.db")
    store = SQLiteEventStore(path)
    cfg = improved_config(
        compaction_soft_ratio=0.0,
        compaction_keep_recent_turns=2,
        compaction_keep_recent_steps=8,
        context_window=40_000,
        output_reserve=200,
        tool_result_fold_bytes=0,
    )
    sizes = iter([1000, 1000, *([16_000] * 9)])
    tools = registry(
        read_handler=lambda arguments, ctx: Completed("Z" * next(sizes))
    )

    def respond(request, *, attempt, cancel):
        if (
            "Output exactly two sections in order:"
            in request.messages[-1].content
        ):
            return ModelResponse(content="[Task summary]\nearly tiny steps")
        if any(
            "[Folded tool result:" in m.content for m in request.messages
        ):
            return ModelResponse(content="recovered via folding")
        return ModelResponse(
            tool_calls=(call(),), finish_reason=FinishReason.TOOL_CALLS
        )

    out = await AgentLoop().run(
        context(
            store,
            FakeProvider([respond for _ in range(30)]),
            tools,
            FakeDelivery(),
            config=cfg,
            initial_input="q " + "x" * 5000,
        )
    )
    assert out.status == TurnStatus.SUCCEEDED
    assert out.content == "recovered via folding"
    mem_surface = await store.load_surface("s")
    epochs = [
        e
        for e in await store.load_recovery("s")
        if e.surface_op == SurfaceOp.EPOCH
    ]
    assert any(e.payload.get("fold_before_seq", 0) > 0 for e in epochs)
    store.close()

    reopened = SQLiteEventStore(path)
    disk_surface = await reopened.load_surface("s")
    assert [e.event_id for e in disk_surface] == [
        e.event_id for e in mem_surface
    ]
    a = project_events(
        mem_surface, session_id="s", turn=2, step=1, config=cfg, tools=()
    )
    state = ProjectionState(session_id="s", config=cfg, tools=())
    state.seed(disk_surface)
    b = state.project(turn=2, step=1)
    assert a.request.canonical_bytes() == b.request.canonical_bytes()
    reopened.close()


@pytest.mark.asyncio
async def test_legacy_empty_summary_still_fails_closed() -> None:
    store = InMemoryEventStore()
    provider = FakeProvider(
        [ModelResponse(content=""), ModelResponse(content="unreachable")]
    )
    outcome = await AgentLoop().run(
        context(
            store,
            provider,
            registry(),
            FakeDelivery(),
            initial_input="y" * 6000,
            config=config(
                compaction_prompt="compact",
                context_window=1000,
                output_reserve=0,
            ),
        )
    )
    assert outcome.status == TurnStatus.FAILED
    assert "empty or non-shrinking" in str(outcome.error)
