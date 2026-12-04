from __future__ import annotations

import asyncio
import json
import tempfile
import time
from pathlib import Path

from helpers import FakeDelivery, FakeProvider, config

from nextloop import (
    AgentLoop,
    EventType,
    InMemoryEventStore,
    Message,
    ModelResponse,
    NewEvent,
    SQLiteEventStore,
    SurfaceOp,
    ToolRegistry,
    TurnContext,
    TurnTrace,
)
from nextloop.adapters.observing import query_history
from nextloop.events.codec import message_to_data


async def _seed_history(store, turns: int = 700) -> int:
    epoch, _, _ = await store.attach_writer("s")
    seq = 1
    for turn in range(1, turns + 1):
        drafts = [
            NewEvent(
                EventType.INPUT_ACCEPTED,
                turn=turn,
                step=0,
                payload={"input_id": f"in-{turn}", "content": f"task {turn}"},
                event_id=f"e{seq}",
            ),
            NewEvent(
                EventType.TURN_START, turn=turn, step=0, event_id=f"e{seq + 1}"
            ),
            NewEvent(
                EventType.STEP_START, turn=turn, step=1, event_id=f"e{seq + 2}"
            ),
            NewEvent(
                EventType.USER_MESSAGE,
                turn=turn,
                step=1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "input_id": f"in-{turn}",
                    "message": message_to_data(
                        Message(role="user", content=f"task {turn}")
                    ),
                },
                event_id=f"e{seq + 3}",
            ),
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                turn=turn,
                step=1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "message": message_to_data(
                        Message(role="assistant", content=f"answer {turn}")
                    )
                },
                event_id=f"e{seq + 4}",
            ),
            NewEvent(
                EventType.FINAL_MESSAGE,
                turn=turn,
                step=1,
                payload={
                    "final_message_id": f"fin-{turn}",
                    "content": f"answer {turn}",
                },
                event_id=f"e{seq + 5}",
            ),
            NewEvent(
                EventType.STEP_END, turn=turn, step=1, event_id=f"e{seq + 6}"
            ),
            NewEvent(
                EventType.TURN_END,
                turn=turn,
                step=1,
                payload={
                    "status": "succeeded",
                    "final_message_id": f"fin-{turn}",
                },
                event_id=f"e{seq + 7}",
            ),
            NewEvent(
                EventType.DELIVERY_COMMITTED,
                turn=turn,
                step=1,
                payload={"final_message_id": f"fin-{turn}"},
                event_id=f"e{seq + 8}",
            ),
        ]
        await store.append("s", epoch, seq, drafts)
        seq += len(drafts)
    return turns


async def measure(directory: Path) -> dict[str, float]:
    report = {}
    for backend in ("memory", "sqlite"):
        store = (
            InMemoryEventStore()
            if backend == "memory"
            else SQLiteEventStore(str(directory / f"{backend}.db"))
        )
        turns = await _seed_history(store, 700)
        started = time.perf_counter()
        outcome = await AgentLoop().run(
            TurnContext(
                session_id="s",
                input_id=f"in-{turns + 1}",
                initial_input="hello",
                config=config(),
                store=store,
                provider=FakeProvider([ModelResponse(content="hi")]),
                tools=ToolRegistry(),
                delivery=FakeDelivery(),
            )
        )
        report[f"{backend}_single_turn_ms"] = (
            time.perf_counter() - started
        ) * 1000
        assert outcome.status == "succeeded"
        started = time.perf_counter()
        records = await query_history(store, "s", from_turn=turns + 1)
        report[f"{backend}_latest_turn_query_ms"] = (
            time.perf_counter() - started
        ) * 1000
        assert any(
            isinstance(r, TurnTrace) and r.turn == turns + 1 for r in records
        )
        close = getattr(store, "close", None)
        if close is not None:
            close()
    return report


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        print(json.dumps(asyncio.run(measure(Path(d))), sort_keys=True))
