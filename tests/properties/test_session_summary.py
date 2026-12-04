from __future__ import annotations

import json
import random

import pytest

from nextloop import (
    Event,
    EventType,
    InvariantViolation,
    NewEvent,
    SurfaceOp,
)
from nextloop.events.approval import pending_approval
from nextloop.events.pending import completed_input_outcome, pending_inputs
from nextloop.events.repair import active_resource_locks, repair_events
from nextloop.events.summary import SessionSummary


def _apply(events: list[Event], drafts: list[NewEvent]) -> list[Event]:
    committed = []
    for draft in drafts:
        seq = len(events) + len(committed) + 1
        committed.append(
            Event(
                session_id="s",
                seq=seq,
                turn=draft.turn,
                step=draft.step,
                attempt=draft.attempt,
                writer_epoch=1,
                event_id=f"e{seq}",
                event_type=draft.event_type,
                surface_op=draft.surface_op,
                payload=json.loads(json.dumps(draft.payload)),
                occurred_at="2026-01-01T00:00:00+00:00",
            )
        )
    events.extend(committed)
    return committed


@pytest.mark.parametrize("seed", range(45))
def test_session_summary_matches_pure_folds_and_json_roundtrip(
    seed: int,
) -> None:
    rng = random.Random(seed)
    events: list[Event] = []
    summary = SessionSummary("s")
    fed_seq = 0
    turn = 0
    for _ in range(30):
        if not summary.open_turns and turn < 5:
            turn += 1
            iid = rng.choice(["a", "b", f"in-{turn}"])
            content = summary.accepted_inputs.get(iid, f"body-{turn}")
            _apply(
                events,
                [
                    NewEvent(
                        EventType.INPUT_ACCEPTED,
                        turn=turn,
                        step=0,
                        payload={"input_id": iid, "content": content},
                    ),
                    NewEvent(EventType.TURN_START, turn=turn, step=0),
                    NewEvent(EventType.STEP_START, turn=turn, step=1),
                    NewEvent(
                        EventType.USER_MESSAGE,
                        turn=turn,
                        step=1,
                        surface_op=SurfaceOp.APPEND,
                        payload={
                            "input_id": iid,
                            "message": {"role": "user", "content": content},
                        },
                    ),
                ],
            )
        elif summary.open_turns:
            current = next(iter(summary.open_turns))
            choice = rng.randrange(5)
            if choice == 0:
                op = f"op-{current}"
                _apply(
                    events,
                    [
                        NewEvent(
                            EventType.TOOL_RESULT,
                            turn=current,
                            step=1,
                            surface_op=SurfaceOp.APPEND,
                            payload={
                                "call_id": "c1",
                                "operation_id": op,
                                "message": {"role": "tool", "content": "lost"},
                                "outcome": {
                                    "kind": "uncertain_hanging",
                                    "content": "lost",
                                    "resource_locks": ["fs", "db"],
                                },
                            },
                        )
                    ],
                )
            elif choice == 1:
                _apply(
                    events,
                    [
                        NewEvent(
                            EventType.RECONCILIATION_RESULT,
                            turn=current,
                            step=1,
                            surface_op=SurfaceOp.APPEND,
                            payload={
                                "call_id": "c1",
                                "operation_id": f"op-{max(1, current - 1)}",
                                "message": {"role": "user", "content": "ok"},
                                "outcome": {
                                    "kind": "completed",
                                    "content": "ok",
                                    "release_resources": ["fs"],
                                },
                            },
                        )
                    ],
                )
            elif choice == 2:
                fin = f"fin-{current}"
                _apply(
                    events,
                    [
                        NewEvent(EventType.STEP_END, turn=current, step=1),
                        NewEvent(
                            EventType.TURN_END,
                            turn=current,
                            step=1,
                            payload={
                                "status": "succeeded",
                                "final_message_id": fin,
                            },
                        ),
                        *(
                            [
                                NewEvent(
                                    EventType.DELIVERY_UNKNOWN,
                                    turn=current,
                                    step=1,
                                    payload={
                                        "final_message_id": fin,
                                        "error": "timeout",
                                    },
                                )
                            ]
                            if rng.choice([True, False])
                            else [
                                NewEvent(
                                    EventType.DELIVERY_COMMITTED,
                                    turn=current,
                                    step=1,
                                    payload={"final_message_id": fin},
                                )
                            ]
                        ),
                    ],
                )
            elif choice == 3:
                repair = repair_events(events)
                if repair.events:
                    _apply(events, list(repair.events))
            else:
                _apply(
                    events,
                    [
                        NewEvent(
                            EventType.RESOURCE_RELEASED,
                            turn=current,
                            step=0,
                            payload={
                                "resource": "db",
                                "actor": "op",
                                "evidence": "ok",
                            },
                        )
                    ],
                )
        summary.feed(events[fed_seq:])
        fed_seq = len(events)
        rebuilt = SessionSummary.from_events("s", events)
        roundtripped = SessionSummary.from_dict(
            "s", json.loads(json.dumps(rebuilt.to_dict()))
        )
        for candidate in (summary, rebuilt, roundtripped):
            assert candidate.pending_inputs() == pending_inputs(events)
            assert candidate.approval == pending_approval(events)
            assert candidate.resource_locks() == active_resource_locks(events)
            assert candidate.last_turn == max(
                (e.turn for e in events), default=0
            )
            for iid in {"a", "b", "in-1", "in-2", "in-3"}:
                content = candidate.accepted_inputs.get(iid, "body-1")
                assert candidate.completed_outcome(
                    iid, content
                ) == completed_input_outcome(events, "s", iid, content)
            if "a" in candidate.accepted_inputs:
                with pytest.raises(InvariantViolation):
                    candidate.completed_outcome("a", "CONFLICT")
