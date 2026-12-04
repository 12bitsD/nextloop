from __future__ import annotations

import asyncio
import random

import pytest
from helpers import FakeDelivery, FakeProvider, context

from nextloop import (
    AgentLoop,
    Cancelled,
    Completed,
    EventType,
    InMemoryEventStore,
    ModelResponse,
    NewEvent,
    SQLiteOutbox,
    ToolCall,
    ToolExecutionMode,
    ToolRegistry,
    ToolResultMode,
    ToolSpec,
    UncertainHanging,
)
from nextloop.execute.batch import BatchExecutor


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(35))
async def test_batch_executor_matches_reference_scheduler(seed: int) -> None:
    rng = random.Random(seed)
    max_parallel = rng.choice([1, 2, 3])
    tools = ToolRegistry()
    in_flight = 0
    peak = 0
    started: list[str] = []
    planned: dict[str, object] = {}
    modes: dict[str, ToolExecutionMode] = {}

    for idx in range(rng.randint(1, 7)):
        name = f"t{idx}"
        mode = rng.choice(
            [ToolExecutionMode.PARALLEL, ToolExecutionMode.EXCLUSIVE]
        )
        modes[name] = mode
        planned[name] = rng.choice(
            [
                Completed("ok"),
                Completed("bad", is_error=True),
                Completed("stop", concludes_turn=True),
                UncertainHanging("lost", resource_locks=(name,)),
                Cancelled(settled=False),
            ]
        )

        async def handler(arguments, ctx, name=name):
            nonlocal in_flight, peak
            started.append(name)
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0)
            in_flight -= 1
            return planned[name]

        tools.register(
            ToolSpec(
                name,
                name,
                {"type": "object"},
                mode=mode,
                result_mode=ToolResultMode.FULL,
            ),
            handler,
        )

    calls = [ToolCall(f"c{i}", f"t{i}", "{}") for i in range(len(modes))]
    committed: list[str] = []
    executor = BatchExecutor(tools, max_parallel)

    async def commit(events):
        for event in events:
            if event.event_type == EventType.TOOL_CALL:
                committed.append(str(event.payload["name"]))

    async def check_writer():
        return None

    result = await executor.execute(
        calls,
        session_id="s",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
        active_resources=frozenset(),
        commit=commit,
        check_writer=check_writer,
    )
    assert len(result.outcomes) == len(calls)
    assert [call.name for call, _, _ in result.outcomes] == [
        c.name for c in calls
    ]
    assert peak <= max_parallel
    assert committed == started

    expected_started: list[str] = []
    stopped = False
    for call in calls:
        if stopped:
            break
        expected_started.append(call.name)
        outcome = planned[call.name]
        if modes[call.name] == ToolExecutionMode.EXCLUSIVE:
            if (
                isinstance(outcome, (Cancelled, UncertainHanging))
                or isinstance(outcome, Completed)
                and (outcome.is_error or outcome.concludes_turn)
            ):
                stopped = True
        elif isinstance(outcome, (Cancelled, UncertainHanging)) or (
            isinstance(outcome, Completed) and outcome.concludes_turn
        ):
            stopped = True
    assert started[: len(expected_started)] == expected_started
    if len(started) < len(calls):
        for _call, _, outcome in result.outcomes[len(started) :]:
            assert type(outcome).__name__ == "Skipped"


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(12))
async def test_outbox_cursor_closed_prefix_and_bounded_attempts(
    seed: int, tmp_path
) -> None:
    rng = random.Random(seed)
    store = InMemoryEventStore()
    loop = AgentLoop()
    closed_count = rng.randint(1, 4)
    for turn in range(1, closed_count + 1):
        await loop.run(
            context(
                store,
                FakeProvider([ModelResponse(content=f"done-{turn}")]),
                ToolRegistry(),
                FakeDelivery(),
                input_id=f"in-{turn}",
            )
        )
    exported: list[object] = []
    fail_remaining = rng.randint(0, 5)

    class FlakyExporter:
        async def export(self, record):
            nonlocal fail_remaining
            if fail_remaining > 0:
                fail_remaining -= 1
                raise RuntimeError("transient")
            exported.append(record)

    outbox = SQLiteOutbox(
        store,
        str(tmp_path / f"outbox-{seed}.db"),
        [FlakyExporter()],
        max_attempts=3,
    )
    previous_watermark = 0
    for _ in range(6):
        await outbox.export_pending("s")
        watermark = outbox.watermark("s")
        assert watermark >= previous_watermark
        previous_watermark = watermark

    open_turn = closed_count + 1
    epoch, tail, _ = await store.attach_writer("s")
    open_start_seq = tail + 2
    await store.append(
        "s",
        epoch,
        tail + 1,
        [
            NewEvent(
                EventType.INPUT_ACCEPTED,
                turn=open_turn,
                step=0,
                payload={"input_id": "open", "content": "wait"},
            ),
            NewEvent(EventType.TURN_START, turn=open_turn, step=0),
        ],
    )
    before_open = list(exported)
    await outbox.export_pending("s")
    assert outbox.watermark("s") <= open_start_seq - 1
    assert exported == before_open
    await loop.recover("s", store, FakeDelivery())
    await outbox.export_pending("s")
    assert len(exported) > len(before_open)

    if fail_remaining >= 3 or outbox.gaps("s"):
        for gap in outbox.gaps("s"):
            assert gap.from_seq <= gap.to_seq
    outbox.delete_session("s")
    await store.delete_session("s")
    snapshot = list(exported)
    from nextloop import SessionDeletedError

    with pytest.raises(SessionDeletedError):
        await outbox.export_pending("s")
    await outbox.export_pending()
    assert exported == snapshot
    outbox.close()
