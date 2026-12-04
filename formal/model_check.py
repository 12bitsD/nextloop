from __future__ import annotations

import sys
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from nextloop.contracts import (  # noqa: E402
    EVENT_SCHEMA_VERSION,
    ApprovalItem,
    ApprovalRequest,
    Completed,
    Event,
    EventType,
    InvariantViolation,
    Message,
    NewEvent,
    Skipped,
    SurfaceOp,
    ToolCall,
    ToolOutcome,
    ToolSpec,
    TraceRecord,
    UncertainHanging,
    canonical_json_str,
)
from nextloop.events.approval import (  # noqa: E402
    approval_decision_event,
    approval_requested_event,
    pending_approval,
)
from nextloop.events.codec import (  # noqa: E402
    is_surface_event,
    message_to_data,
)
from nextloop.events.outcome import outcome_event, reconciliation_event  # noqa: E402
from nextloop.events.pending import (  # noqa: E402
    completed_input_outcome,
    pending_inputs,
)
from nextloop.events.repair import (  # noqa: E402
    RepairDecision,
    _repair_turn,
    active_resource_locks,
    pending_final_messages,
    repair_events,
)
from nextloop.events.trace import (  # noqa: E402
    TraceProjector,
    _SessionState,
    project_traces,
)

MUTATIONS = frozenset(
    {
        "ce1_skip_undispatched_approval_recovery",
        "ce2_flat_set_resource_unlock",
        "skip_writer_fence_before_dispatch",
        "deliver_before_turn_end_commit",
        "allow_resume_after_tool_call",
        "allow_non_idempotent_reconciliation",
        "allow_conflicting_input_id",
        "drop_input_accepted_from_surface",
        "trace_seed_without_watermark",
        "tombstone_allows_recreate",
    }
)

SPECS: Mapping[str, ToolSpec] = {
    "read": ToolSpec(
        "read",
        "Read db",
        {"type": "object"},
        effect="read_only",
        resources=("db",),
    ),
    "sync": ToolSpec(
        "sync",
        "Sync fs",
        {"type": "object"},
        effect="idempotent",
        resources=("fs",),
    ),
    "write": ToolSpec(
        "write",
        "Write fs",
        {"type": "object"},
        effect="non_idempotent",
        resources=("fs",),
    ),
}

BATCHES: tuple[tuple[tuple[str, bool], ...], ...] = (
    (("read", False),),
    (("sync", False),),
    (("write", False),),
    (("sync", False), ("sync", False)),
    (("write", True), ("sync", True)),
    (("read", True),),
)

POST_TURN_TYPES = frozenset(
    {
        EventType.DELIVERY_COMMITTED,
        EventType.DELIVERY_UNKNOWN,
        EventType.CANCELLATION_REQUESTED,
        EventType.RESOURCE_RELEASED,
    }
)


@dataclass(frozen=True)
class ModelState:
    events: tuple[Event, ...] = ()
    epoch: int = 1
    lease_until: int = 2
    clock: int = 0
    deleted: bool = False
    dispatched: tuple[str, ...] = ()
    delivered: tuple[str, ...] = ()
    pending_calls: tuple[tuple[str, str, str], ...] = ()
    call_index: int = 0
    origin: tuple[int, int, str] | None = None
    approval_expires: int = 0
    deleted_at_seq: int = 0
    stale_writes: int = 0


@dataclass(frozen=True)
class Violation:
    invariant: str
    detail: str
    trace: tuple[str, ...]

    def __str__(self) -> str:
        steps = "\n".join(
            f"  {index}. {step}" for index, step in enumerate(self.trace)
        )
        return (
            f"{self.invariant}: {self.detail}\ncounterexample trace:\n{steps}"
        )


@dataclass(frozen=True)
class CheckResult:
    explored_states: int
    explored_transitions: int
    exhausted: bool
    violation: Violation | None


@dataclass(frozen=True)
class Hooks:
    repair: Callable[[Sequence[Event]], RepairDecision] = repair_events
    locks: Callable[[Sequence[Event]], frozenset[str]] = active_resource_locks
    is_surface: Callable[[EventType, SurfaceOp], bool] = is_surface_event
    projector_factory: Callable[[], TraceProjector] = TraceProjector
    fence_before_dispatch: bool = True
    deliver_before_commit: bool = False
    guard_resume_dispatch: bool = True
    guard_non_idempotent_reconcile: bool = True
    guard_input_conflict: bool = True
    guard_tombstone: bool = True


def hooks_for(mutations: frozenset[str]) -> Hooks:
    hooks = Hooks()
    if "ce1_skip_undispatched_approval_recovery" in mutations:

        def buggy_repair(events: Sequence[Event]) -> RepairDecision:
            starts = {
                e.turn for e in events if e.event_type == EventType.TURN_START
            }
            closed = {
                e.turn for e in events if e.event_type == EventType.TURN_END
            }
            interrupted = sorted(starts - closed)
            new_events = [
                draft
                for turn in interrupted
                for draft in _repair_turn(
                    turn, [e for e in events if e.turn == turn], {}
                )
            ]
            return RepairDecision(
                events=tuple(new_events),
                interrupted_turns=tuple(interrupted),
                active_resource_locks=active_resource_locks(events),
            )

        hooks = replace(hooks, repair=buggy_repair)
    if "ce2_flat_set_resource_unlock" in mutations:

        def buggy_locks(events: Sequence[Event]) -> frozenset[str]:
            locks: set[str] = set()
            for event in events:
                if event.event_type == EventType.RESOURCE_RELEASED:
                    locks.discard(str(event.payload.get("resource", "")))
                    continue
                if event.event_type not in (
                    EventType.TOOL_RESULT,
                    EventType.RECONCILIATION_RESULT,
                ):
                    continue
                outcome = event.payload.get("outcome", {})
                if not isinstance(outcome, dict):
                    continue
                kind = outcome.get("kind")
                if kind == "uncertain_hanging" or (
                    kind == "cancelled" and not outcome.get("settled", False)
                ):
                    locks.update(outcome.get("resource_locks", ()))
                elif kind == "completed":
                    locks.difference_update(
                        outcome.get("release_resources", ())
                    )
            return frozenset(locks)

        hooks = replace(hooks, locks=buggy_locks)
    if "drop_input_accepted_from_surface" in mutations:
        hooks = replace(
            hooks,
            is_surface=lambda event_type, surface_op: (
                surface_op != SurfaceOp.NONE
                or event_type == EventType.TOOL_BATCH_REJECTED
            ),
        )
    if "trace_seed_without_watermark" in mutations:

        class BuggyProjector(TraceProjector):
            def seed(self, events: Sequence[Event]) -> None:
                for event in events:
                    state = self._sessions.setdefault(
                        event.session_id, _SessionState()
                    )
                    self._fold(state, event)
                    state.last_seq = max(state.last_seq, event.seq)

        hooks = replace(hooks, projector_factory=BuggyProjector)
    flags = {
        "skip_writer_fence_before_dispatch": ("fence_before_dispatch", False),
        "deliver_before_turn_end_commit": ("deliver_before_commit", True),
        "allow_resume_after_tool_call": ("guard_resume_dispatch", False),
        "allow_non_idempotent_reconciliation": (
            "guard_non_idempotent_reconcile",
            False,
        ),
        "allow_conflicting_input_id": ("guard_input_conflict", False),
        "tombstone_allows_recreate": ("guard_tombstone", False),
    }
    for mutation, (field_name, value) in flags.items():
        if mutation in mutations:
            hooks = replace(hooks, **{field_name: value})
    return hooks


def _ne(
    kind: EventType,
    turn: int,
    step: int,
    payload: dict[str, Any] | None = None,
    surface: SurfaceOp = SurfaceOp.NONE,
) -> NewEvent:
    return NewEvent(
        kind, turn=turn, step=step, surface_op=surface, payload=payload or {}
    )


def _msg_ne(
    kind: EventType,
    turn: int,
    step: int,
    message: Message,
    **extra: Any,
) -> NewEvent:
    return _ne(
        kind,
        turn,
        step,
        {"message": message_to_data(message), **extra},
        SurfaceOp.APPEND,
    )


def _clock_iso(clock: int) -> str:
    return f"2026-01-01T00:00:0{clock}+00:00"


def _materialize(
    base_seq: int, drafts: Sequence[NewEvent], epoch: int, clock: int
) -> tuple[Event, ...]:
    return tuple(
        Event(
            session_id="s",
            seq=base_seq + offset,
            turn=d.turn,
            step=d.step,
            attempt=d.attempt,
            writer_epoch=epoch,
            event_id=f"e{base_seq + offset}",
            event_type=d.event_type,
            surface_op=d.surface_op,
            payload=dict(d.payload),
            occurred_at=_clock_iso(clock),
        )
        for offset, d in enumerate(drafts, start=1)
    )


def _append(
    state: ModelState,
    drafts: Sequence[NewEvent],
    *,
    guard_tombstone: bool = True,
) -> ModelState | None:
    if (state.deleted and guard_tombstone) or state.clock >= state.lease_until:
        return None
    fresh = _materialize(len(state.events), drafts, state.epoch, state.clock)
    return replace(state, events=(*state.events, *fresh))


def _open_turn(events: Sequence[Event]) -> int | None:
    starts = {e.turn for e in events if e.event_type == EventType.TURN_START}
    closed = {e.turn for e in events if e.event_type == EventType.TURN_END}
    open_turns = sorted(starts - closed)
    return open_turns[0] if open_turns else None


def _current_step(events: Sequence[Event], turn: int) -> int:
    return max((e.step for e in events if e.turn == turn), default=0)


def _has_open_step(events: Sequence[Event], turn: int) -> bool:
    started = {
        e.step
        for e in events
        if e.turn == turn and e.event_type == EventType.STEP_START
    }
    ended = {
        e.step
        for e in events
        if e.turn == turn and e.event_type == EventType.STEP_END
    }
    return bool(started - ended)


def _accepted_map(events: Sequence[Event]) -> dict[str, str]:
    return {
        str(e.payload["input_id"]): str(e.payload["content"])
        for e in events
        if e.event_type == EventType.INPUT_ACCEPTED
    }


def _reference_locks(events: Sequence[Event]) -> frozenset[str]:
    holders: dict[str, set[str]] = {}
    for event in events:
        if event.event_type == EventType.RESOURCE_RELEASED:
            holders.pop(str(event.payload["resource"]), None)
            continue
        if event.event_type not in (
            EventType.TOOL_RESULT,
            EventType.RECONCILIATION_RESULT,
        ):
            continue
        op = str(event.payload["operation_id"])
        outcome = event.payload["outcome"]
        kind = outcome["kind"]
        if kind == "uncertain_hanging" or (
            kind == "cancelled" and not outcome.get("settled", False)
        ):
            for resource in outcome.get("resource_locks", ()):
                holders.setdefault(str(resource), set()).add(op)
        elif kind == "completed":
            for resource in outcome.get("release_resources", ()):
                owners = holders.get(str(resource))
                if owners is not None:
                    owners.discard(op)
                    if not owners:
                        holders.pop(str(resource), None)
    return frozenset(r for r, owners in holders.items() if owners)


def check_invariants(state: ModelState, hooks: Hooks) -> str | None:
    events = state.events
    if any(e.seq != i for i, e in enumerate(events, start=1)):
        return "INV-LOG-1: non-contiguous seq"
    if len({e.event_id for e in events}) != len(events):
        return "INV-LOG-1: duplicate event_id"
    turns = [
        e.turn
        for e in events
        if e.event_type not in POST_TURN_TYPES
        or e.event_type
        in (EventType.CANCELLATION_REQUESTED, EventType.RESOURCE_RELEASED)
    ]
    if turns != sorted(turns):
        return "INV-LOG-3: turn coordinates regressed"
    if state.deleted and len(events) > state.deleted_at_seq:
        return "INV-DELETE-1: event appended after tombstone"
    if state.stale_writes:
        return "INV-TOOL-3: expired writer dispatched after lease expiry"

    turn_ends: set[int] = set()
    open_steps: set[tuple[int, int]] = set()
    intents: set[tuple[int, int, str]] = set()
    rejected: set[tuple[int, int]] = set()
    grants: dict[str, int] = {}
    first_call_seq: dict[str, int] = {}
    call_names: dict[str, str] = {}
    finals: dict[str, int] = {}
    delivered_seqs: set[str] = set()
    reconciled: set[str] = set()

    for event in events:
        if event.turn in turn_ends and event.event_type not in POST_TURN_TYPES:
            return (
                f"INV-TURN-3: {event.event_type} after TURN_END({event.turn})"
            )
        kind = event.event_type
        if kind == EventType.STEP_START:
            open_steps.add((event.turn, event.step))
        elif kind == EventType.STEP_END:
            if (event.turn, event.step) not in open_steps:
                return "INV-TURN-2: unmatched STEP_END"
            open_steps.discard((event.turn, event.step))
        elif kind == EventType.TURN_END:
            if event.turn in turn_ends:
                return f"INV-TURN-1: duplicate TURN_END({event.turn})"
            if any(t == event.turn for t, _ in open_steps):
                return f"INV-TURN-2: TURN_END({event.turn}) with open step"
            turn_ends.add(event.turn)
        elif kind == EventType.ASSISTANT_MESSAGE:
            for call in event.payload["message"].get("tool_calls", ()):
                intents.add((event.turn, event.step, str(call["call_id"])))
        elif kind == EventType.TOOL_BATCH_REJECTED:
            rejected.add((event.turn, event.step))
        elif kind == EventType.APPROVAL_GRANTED:
            grants[str(event.payload["approval_id"])] = event.seq
        elif kind == EventType.TOOL_CALL:
            op = str(event.payload["operation_id"])
            first_call_seq.setdefault(op, event.seq)
            call_names[op] = str(event.payload["name"])
        elif kind in (EventType.TOOL_RESULT, EventType.RECONCILIATION_RESULT):
            o_turn = int(event.payload.get("origin_turn", event.turn))
            o_step = int(event.payload.get("origin_step", event.step))
            call_id = str(event.payload["call_id"])
            if (o_turn, o_step) in rejected:
                return "INV-TOOL-1: TOOL_RESULT for rejected batch"
            if (
                kind == EventType.TOOL_RESULT
                and (o_turn, o_step, call_id) not in intents
            ):
                return f"INV-TOOL-1: orphan TOOL_RESULT for {call_id}"
            if kind == EventType.RECONCILIATION_RESULT:
                op = str(event.payload["operation_id"])
                name = call_names.get(op)
                if name is not None and SPECS[name].effect == "non_idempotent":
                    return "INV-TOOL-5: reconciled NON_IDEMPOTENT operation"
                outcome = event.payload["outcome"]
                if outcome["kind"] == "completed" and not outcome.get(
                    "is_error"
                ):
                    if op in reconciled:
                        return f"INV-TOOL-5: duplicate reconciliation for {op}"
                    reconciled.add(op)
        elif kind == EventType.FINAL_MESSAGE:
            finals[str(event.payload["final_message_id"])] = event.seq
        elif kind == EventType.DELIVERY_COMMITTED:
            fid = str(event.payload["final_message_id"])
            if fid not in finals or finals[fid] >= event.seq:
                return "INV-TURN-4: delivery committed before FINAL_MESSAGE"
            if event.turn not in turn_ends:
                return "INV-TURN-4: delivery committed before TURN_END"
            delivered_seqs.add(fid)

    if any(fid not in finals for fid in state.delivered):
        return "INV-TURN-4: delivered before FINAL_MESSAGE commit"
    if len(set(state.dispatched)) != len(state.dispatched):
        return "INV-TOOL-3: operation dispatched more than once"
    for event in events:
        if event.event_type != EventType.APPROVAL_REQUESTED:
            continue
        approval_id = str(event.payload["approval_id"])
        for item in event.payload["items"]:
            op = str(item["operation_id"])
            if op in state.dispatched:
                grant_seq = grants.get(approval_id)
                call_seq = first_call_seq.get(op)
                if grant_seq is None or (
                    call_seq is not None and grant_seq > call_seq
                ):
                    return (
                        f"INV-APPROVAL-1: {op} dispatched before durable grant"
                    )

    seen_inputs: dict[str, str] = {}
    for event in events:
        if event.event_type == EventType.INPUT_ACCEPTED:
            iid = str(event.payload["input_id"])
            content = str(event.payload["content"])
            if iid in seen_inputs and seen_inputs[iid] != content:
                return f"INV-INPUT-2: conflicting content for {iid}"
            seen_inputs[iid] = content

    once = hooks.repair(events)
    repaired_log = (
        *events,
        *_materialize(len(events), once.events, state.epoch, state.clock),
    )
    if hooks.repair(repaired_log).events:
        return "INV-RECOVER-1: repair is not a fixpoint"
    if hooks.locks(events) != _reference_locks(events):
        return (
            "INV-LOCK-1: active_resource_locks diverges from holder reference"
        )

    whole = project_traces(events)
    incremental = hooks.projector_factory()
    chunked: list[TraceRecord] = []
    for event in events:
        chunked.extend(incremental.feed([event]))
    if tuple(chunked) != whole:
        return "INV-TRACE-1: chunked feed diverges from project_traces"

    seeded = hooks.projector_factory()
    half = len(events) // 2
    seeded.seed(events[:half])
    seeded.seed(events)
    open_turn = _open_turn(events)
    if open_turn is not None and open_turn in seeded._sessions["s"].open_turns:
        expected = [e.seq for e in events if e.turn == open_turn]
        actual = seeded._sessions["s"].open_turns[open_turn].source_seqs
        if actual != expected[: len(actual)]:
            return "INV-TRACE-1: seed re-folded events below watermark"

    pending = pending_approval(events)
    if open_turn is None and pending is not None:
        ops = {item.operation_id for item in pending.items}
        if any(
            e.event_type == EventType.TOOL_CALL
            and e.payload.get("operation_id") in ops
            for e in events
        ):
            return f"INV-APPROVAL-2: deadlocked approval {pending.approval_id}"

    epoch_seq = max(
        (e.seq for e in events if e.surface_op == SurfaceOp.EPOCH), default=1
    )
    surface = tuple(
        e
        for e in events
        if e.seq >= epoch_seq and hooks.is_surface(e.event_type, e.surface_op)
    )
    inc_surface: list[Event] = []
    for event in events:
        if event.surface_op == SurfaceOp.EPOCH:
            inc_surface = [event]
        elif hooks.is_surface(event.event_type, event.surface_op):
            inc_surface.append(event)
    if tuple(inc_surface) != surface:
        return "INV-SURFACE-1: incremental surface diverges from watermark fold"

    accepted_in_surface = {
        str(e.payload["input_id"])
        for e in surface
        if e.event_type == EventType.INPUT_ACCEPTED
    }
    consumed = {
        str(e.payload["input_id"])
        for e in events
        if e.event_type == EventType.USER_MESSAGE and e.payload.get("input_id")
    }
    last_accept_seq = {
        str(e.payload["input_id"]): e.seq
        for e in events
        if e.event_type == EventType.INPUT_ACCEPTED
    }
    for item in pending_inputs(events):
        if (
            item.input_id not in consumed
            and last_accept_seq[item.input_id] >= epoch_seq
            and item.input_id not in accepted_in_surface
        ):
            return f"INV-SURFACE-1: pending input {item.input_id} missing from surface"

    if {m.final_message_id for m in pending_final_messages(events)} != (
        finals.keys() - delivered_seqs
    ):
        return "INV-TURN-4: pending_final_messages mismatch"
    return None


def _resume_transitions(
    state: ModelState, hooks: Hooks, pending: ApprovalRequest, last_turn: int
) -> list[tuple[str, ModelState]]:
    out: list[tuple[str, ModelState]] = []
    events = state.events
    ops = {item.operation_id for item in pending.items}
    started = any(
        e.event_type == EventType.TOOL_CALL
        and e.payload.get("operation_id") in ops
        for e in events
    )
    if started and hooks.guard_resume_dispatch:
        return out
    expired = (
        state.approval_expires > 0 and state.clock >= state.approval_expires
    )
    turn = last_turn + 1
    for decision in (True, False):
        approved = decision and not expired
        resolved = {op: approved for op in ops}
        nxt = _append(
            state,
            [
                _ne(
                    EventType.INPUT_ACCEPTED,
                    turn,
                    0,
                    {"input_id": f"in_r{last_turn}", "content": "r"},
                ),
                _ne(EventType.TURN_START, turn, 0),
                approval_decision_event(
                    EventType.APPROVAL_GRANTED
                    if approved
                    else EventType.APPROVAL_REJECTED,
                    pending,
                    resolved,
                    turn=turn,
                    step=1,
                ),
                _ne(EventType.STEP_START, turn, 1),
            ],
        )
        if nxt is None:
            continue
        calls = tuple(
            (i.call_id, i.name, i.operation_id) for i in pending.items
        )
        origin = (pending.origin_turn, pending.origin_step, "approval")
        if approved:
            nxt = replace(nxt, pending_calls=calls, call_index=0, origin=origin)
        else:
            skipped = [
                replace(
                    outcome_event(
                        ToolCall(cid, name, "{}", operation_id=op),
                        Skipped("Rejected by approval"),
                        turn=turn,
                        step=1,
                    ),
                    payload={
                        **outcome_event(
                            ToolCall(cid, name, "{}", operation_id=op),
                            Skipped("Rejected by approval"),
                            turn=turn,
                            step=1,
                        ).payload,
                        "origin_turn": origin[0],
                        "origin_step": origin[1],
                        "origin_kind": "approval",
                    },
                )
                for cid, name, op in calls
            ]
            nxt = _append(
                nxt,
                [
                    *skipped,
                    _ne(EventType.STEP_END, turn, 1),
                    _ne(EventType.TURN_END, turn, 1, {"status": "succeeded"}),
                ],
            )
        if nxt is not None:
            out.append((f"resume_approval(approve={approved})", nxt))
    return out


def _idle_transitions(
    state: ModelState, hooks: Hooks, last_turn: int
) -> list[tuple[str, ModelState]]:
    out: list[tuple[str, ModelState]] = []
    events = state.events
    if last_turn >= 1:
        out.append(
            (
                "delete_session",
                replace(state, deleted=True, deleted_at_seq=len(events)),
            )
        )
    if pending_approval(events) is None and last_turn < 2:
        input_id, content = ("in_a", "x") if last_turn == 0 else ("in_b", "y")
        try:
            done = completed_input_outcome(events, "s", input_id, content)
        except InvariantViolation:
            done = True
        if done is None and (
            input_id not in _accepted_map(events)
            or _accepted_map(events)[input_id] == content
        ):
            nxt = _append(
                state,
                [
                    _ne(
                        EventType.INPUT_ACCEPTED,
                        last_turn + 1,
                        0,
                        {"input_id": input_id, "content": content},
                    ),
                    _ne(EventType.TURN_START, last_turn + 1, 0),
                ],
                guard_tombstone=hooks.guard_tombstone,
            )
            if nxt is not None:
                out.append((f"begin_turn({input_id}, {content})", nxt))
    return out


def _retry_transitions(
    state: ModelState, hooks: Hooks, last_turn: int
) -> list[tuple[str, ModelState]]:
    out: list[tuple[str, ModelState]] = []
    if last_turn >= 3:
        return out
    events = state.events
    reconciled = {
        str(r.payload["operation_id"])
        for r in events
        if r.event_type == EventType.RECONCILIATION_RESULT
        and r.payload.get("outcome", {}).get("kind") == "completed"
    }
    uncertain = []
    for e in events:
        if (
            e.event_type == EventType.TOOL_RESULT
            and e.payload.get("outcome", {}).get("kind") == "uncertain_hanging"
            and str(e.payload["operation_id"]) not in reconciled
        ):
            op = str(e.payload["operation_id"])
            original = next(
                (
                    c
                    for c in events
                    if c.event_type == EventType.TOOL_CALL
                    and c.payload.get("operation_id") == op
                ),
                None,
            )
            if original is not None:
                uncertain.append(
                    (
                        op,
                        str(original.payload["name"]),
                        str(e.payload["call_id"]),
                        e.turn,
                        e.step,
                    )
                )
    for op, name, call_id, o_turn, o_step in uncertain[:2]:
        spec = SPECS[name]
        if (
            spec.effect == "non_idempotent"
            and hooks.guard_non_idempotent_reconcile
        ):
            continue
        turn = last_turn + 1
        for outcome_kind in ("completed", "uncertain_hanging"):
            outcome: ToolOutcome = (
                Completed("ok")
                if outcome_kind == "completed"
                else UncertainHanging(
                    "lost", resource_locks=tuple(spec.uncertain_resources)
                )
            )
            rec = reconciliation_event(
                ToolCall(call_id, name, "{}", operation_id=op),
                outcome,
                origin_turn=o_turn,
                origin_step=o_step,
                turn=turn,
                step=1,
                release_resources=tuple(spec.uncertain_resources)
                if outcome_kind == "completed"
                else (),
                spec=spec,
            )
            nxt = _append(
                state,
                [
                    _ne(EventType.TURN_START, turn, 0),
                    _ne(EventType.STEP_START, turn, 1),
                    rec,
                    _ne(EventType.STEP_END, turn, 1),
                    _ne(EventType.TURN_END, turn, 1, {"status": "succeeded"}),
                ],
            )
            if nxt is not None:
                out.append((f"retry_operation({op}, {outcome_kind})", nxt))
    return out


def _proposal_transitions(
    state: ModelState, hooks: Hooks, turn: int, step: int
) -> list[tuple[str, ModelState]]:
    out: list[tuple[str, ModelState]] = []
    final_id = f"fin_{turn}_{step}"
    if hooks.deliver_before_commit:
        out.append(
            (
                "deliver_before_commit",
                replace(state, delivered=(*state.delivered, final_id)),
            )
        )
    final_drafts = [
        _msg_ne(
            EventType.ASSISTANT_MESSAGE,
            turn,
            step,
            Message(role="assistant", content="done"),
        ),
        _ne(
            EventType.FINAL_MESSAGE,
            turn,
            step,
            {"final_message_id": final_id, "content": "done"},
        ),
        _ne(EventType.STEP_END, turn, step),
        _ne(
            EventType.TURN_END,
            turn,
            step,
            {"status": "succeeded", "final_message_id": final_id},
        ),
    ]
    nxt = _append(state, final_drafts)
    if nxt is not None:
        out.append(("model_final(crash_before_delivery)", nxt))
        receipt = _append(
            nxt,
            [
                _ne(
                    EventType.DELIVERY_COMMITTED,
                    turn,
                    step,
                    {"final_message_id": final_id},
                )
            ],
        )
        if receipt is not None:
            out.append(
                (
                    "model_final(delivered)",
                    replace(receipt, delivered=(*state.delivered, final_id)),
                )
            )

    rejected = _append(
        state,
        [
            _msg_ne(
                EventType.ASSISTANT_MESSAGE,
                turn,
                step,
                Message(
                    role="assistant",
                    tool_calls=(
                        ToolCall("c_rej", "read", "{}", operation_id="op_rej"),
                    ),
                ),
            ),
            _ne(
                EventType.TOOL_BATCH_REJECTED, turn, step, {"reason": "invalid"}
            ),
            _ne(EventType.STEP_END, turn, step),
        ],
    )
    if rejected is not None:
        out.append(("reject_batch", rejected))

    for batch in BATCHES:
        needs_approval = any(gated for _, gated in batch)
        calls = tuple(
            ToolCall(
                f"c{idx}_{name}",
                name,
                "{}",
                operation_id=f"op_{turn}_{step}_{idx}_{name}",
            )
            for idx, (name, _) in enumerate(batch, start=1)
        )
        intent = _msg_ne(
            EventType.ASSISTANT_MESSAGE,
            turn,
            step,
            Message(role="assistant", tool_calls=calls),
        )
        if needs_approval:
            request = ApprovalRequest(
                approval_id=f"ap_{turn}_{step}",
                origin_turn=turn,
                origin_step=step,
                items=tuple(
                    ApprovalItem(
                        operation_id=str(c.operation_id),
                        call_id=c.call_id,
                        name=c.name,
                        canonical_arguments="{}",
                        policy_version="v1",
                        schema_version=EVENT_SCHEMA_VERSION,
                    )
                    for c in calls
                ),
            )
            nxt = _append(
                state,
                [
                    intent,
                    approval_requested_event(request),
                    _ne(EventType.STEP_END, turn, step),
                    _ne(
                        EventType.TURN_END,
                        turn,
                        step,
                        {"status": "approval_pending"},
                    ),
                ],
            )
            if nxt is not None:
                out.append(
                    (
                        f"request_approval({[c.name for c in calls]})",
                        replace(nxt, approval_expires=state.clock + 2),
                    )
                )
        else:
            nxt = _append(state, [intent])
            if nxt is not None:
                out.append(
                    (
                        f"propose({[c.name for c in calls]})",
                        replace(
                            nxt,
                            pending_calls=tuple(
                                (c.call_id, c.name, str(c.operation_id))
                                for c in calls
                            ),
                            call_index=0,
                            origin=(turn, step, "model"),
                        ),
                    )
                )
    return out


def successors(state: ModelState, hooks: Hooks) -> list[tuple[str, ModelState]]:
    events = state.events
    if (state.deleted and hooks.guard_tombstone) or len(events) > 16:
        return []
    out: list[tuple[str, ModelState]] = []
    turn = _open_turn(events)
    last_turn = max((e.turn for e in events), default=0)
    pending = pending_approval(events)

    if state.clock < 2 and (state.pending_calls or pending is not None):
        out.append(("tick", replace(state, clock=state.clock + 1)))
    if state.epoch < 2 and state.pending_calls:
        out.append(
            (
                f"attach_writer(epoch={state.epoch + 1})",
                replace(
                    state, epoch=state.epoch + 1, lease_until=state.clock + 3
                ),
            )
        )
    if turn is None:
        out.extend(_idle_transitions(state, hooks, last_turn))
    if turn is None or not hooks.guard_resume_dispatch:
        if pending is not None and last_turn < 3:
            out.extend(_resume_transitions(state, hooks, pending, last_turn))
        out.extend(_retry_transitions(state, hooks, last_turn))
        for resource in sorted(_reference_locks(events)):
            nxt = _append(
                state,
                [
                    _ne(
                        EventType.RESOURCE_RELEASED,
                        last_turn,
                        0,
                        {
                            "resource": resource,
                            "actor": "op",
                            "evidence": "checked",
                        },
                    )
                ],
            )
            if nxt is not None:
                out.append((f"release_resource({resource})", nxt))
        if turn is None:
            return out

    step = _current_step(events, turn)
    if not _has_open_step(events, turn) and step < 2:
        drafts = [_ne(EventType.STEP_START, turn, step + 1)]
        if step == 0:
            consumed = {
                str(e.payload.get("input_id"))
                for e in events
                if e.event_type == EventType.USER_MESSAGE
            }
            for iid, content in _accepted_map(events).items():
                if iid not in consumed:
                    drafts.append(
                        _msg_ne(
                            EventType.USER_MESSAGE,
                            turn,
                            1,
                            Message(role="user", content=content),
                            input_id=iid,
                        )
                    )
        nxt = _append(state, drafts)
        if nxt is not None:
            out.append(("begin_step", replace(nxt, origin=None)))

    if turn is not None and step >= 1 and not state.pending_calls:
        existing = _accepted_map(events)
        for input_id, content in (("in_a", "CONFLICT"), ("in_b", "y")):
            if input_id in existing and (
                existing[input_id] == content or hooks.guard_input_conflict
            ):
                continue
            nxt = _append(
                state,
                [
                    _ne(
                        EventType.INPUT_ACCEPTED,
                        turn,
                        step,
                        {"input_id": input_id, "content": content},
                    )
                ],
            )
            if nxt is not None:
                out.append((f"steer({input_id}, {content})", nxt))

    if state.pending_calls and state.call_index < len(state.pending_calls):
        call_id, name, op = state.pending_calls[state.call_index]
        spec = SPECS[name]
        expired = state.clock >= state.lease_until
        if not expired or not hooks.fence_before_dispatch:
            o_turn, o_step, o_kind = state.origin or (turn, step, "model")
            payload: dict[str, Any] = {
                "call_id": call_id,
                "operation_id": op,
                "name": name,
                "arguments": "{}",
                "resources": list(spec.uncertain_resources),
            }
            if o_kind != "model":
                payload.update(
                    origin_turn=o_turn, origin_step=o_step, origin_kind=o_kind
                )
            draft = _ne(EventType.TOOL_CALL, turn, step, payload)
            nxt = (
                replace(
                    state,
                    events=(
                        *events,
                        *_materialize(
                            len(events), [draft], state.epoch, state.clock
                        ),
                    ),
                    stale_writes=state.stale_writes + 1,
                )
                if expired
                else _append(state, [draft])
            )
            if nxt is not None:
                out.append(
                    (
                        "dispatch(" + op + ")",
                        replace(
                            nxt,
                            dispatched=(*state.dispatched, op),
                            call_index=state.call_index + 1,
                        ),
                    )
                )

    if state.pending_calls and state.call_index == len(state.pending_calls):
        o_turn, o_step, o_kind = state.origin or (turn, step, "model")
        for outcome_kind in ("completed", "uncertain_hanging"):
            results = []
            for call_id, name, op in state.pending_calls:
                spec = SPECS[name]
                outcome: ToolOutcome = (
                    Completed("ok")
                    if outcome_kind == "completed"
                    else UncertainHanging(
                        "lost", resource_locks=tuple(spec.uncertain_resources)
                    )
                )
                event = outcome_event(
                    ToolCall(call_id, name, "{}", operation_id=op),
                    outcome,
                    turn=turn,
                    step=step,
                    spec=spec,
                )
                if o_kind != "model":
                    event = replace(
                        event,
                        payload={
                            **event.payload,
                            "origin_turn": o_turn,
                            "origin_step": o_step,
                            "origin_kind": o_kind,
                        },
                    )
                results.append(event)
            status = "succeeded" if outcome_kind == "completed" else "blocked"
            nxt = _append(
                state,
                [
                    *results,
                    _ne(EventType.STEP_END, turn, step),
                    _ne(EventType.TURN_END, turn, step, {"status": status}),
                ],
            )
            if nxt is not None:
                out.append(
                    (
                        f"settle_batch({outcome_kind})",
                        replace(
                            nxt, pending_calls=(), call_index=0, origin=None
                        ),
                    )
                )

    if (
        turn is not None
        and _has_open_step(events, turn)
        and not state.pending_calls
        and not any(
            e.turn == turn
            and e.step == step
            and e.event_type
            in (EventType.ASSISTANT_MESSAGE, EventType.TOOL_BATCH_REJECTED)
            for e in events
        )
    ):
        out.extend(_proposal_transitions(state, hooks, turn, step))

    crashed = hooks.repair(events)
    if crashed.events:
        nxt = replace(
            state,
            events=(
                *events,
                *_materialize(
                    len(events), crashed.events, state.epoch, state.clock
                ),
            ),
        )
        delivered = list(state.delivered)
        for message in pending_final_messages(nxt.events):
            receipt = _append(
                nxt,
                [
                    _ne(
                        EventType.DELIVERY_COMMITTED,
                        message.turn,
                        message.step,
                        {"final_message_id": message.final_message_id},
                    )
                ],
            )
            if receipt is not None:
                nxt = receipt
                delivered.append(message.final_message_id)
        out.append(
            (
                "crash_and_recover",
                replace(
                    nxt,
                    pending_calls=(),
                    call_index=0,
                    origin=None,
                    delivered=tuple(delivered),
                ),
            )
        )
    return out


def _key(state: ModelState) -> tuple[Any, ...]:
    return (
        tuple(
            (
                e.seq,
                e.turn,
                e.step,
                e.attempt,
                e.writer_epoch,
                e.event_type.value,
                e.surface_op.value,
                canonical_json_str(e.payload),
            )
            for e in state.events
        ),
        state.epoch,
        state.lease_until,
        state.clock,
        state.deleted,
        state.dispatched,
        state.delivered,
        state.pending_calls,
        state.call_index,
        state.origin,
        state.approval_expires,
        state.deleted_at_seq,
        state.stale_writes,
    )


def explore(
    mutations: frozenset[str] = frozenset(), *, max_states: int = 30_000
) -> CheckResult:
    hooks = hooks_for(mutations)
    initial = ModelState()
    queue: deque[tuple[ModelState, tuple[str, ...]]] = deque([(initial, ())])
    seen: set[tuple[Any, ...]] = {_key(initial)}
    transitions = 0
    while queue:
        state, trace = queue.popleft()
        violation = check_invariants(state, hooks)
        if violation is not None:
            code, _, detail = violation.partition(": ")
            return CheckResult(
                len(seen), transitions, True, Violation(code, detail, trace)
            )
        for label, nxt in successors(state, hooks):
            transitions += 1
            nxt_key = _key(nxt)
            if nxt_key in seen:
                continue
            if len(seen) >= max_states:
                return CheckResult(len(seen), transitions, False, None)
            seen.add(nxt_key)
            queue.append((nxt, (*trace, label)))
    return CheckResult(len(seen), transitions, True, None)


def main() -> int:
    result = explore(max_states=80_000)
    print(
        f"explored_states={result.explored_states} "
        f"transitions={result.explored_transitions} "
        f"exhausted={result.exhausted}"
    )
    if result.violation is not None:
        print(result.violation)
        return 1
    survivors = 0
    for mutation in sorted(MUTATIONS):
        killed = explore(frozenset({mutation}), max_states=80_000)
        status = "killed" if killed.violation is not None else "SURVIVED"
        detail = (
            f" ({killed.violation.invariant}, {len(killed.violation.trace)} steps)"
            if killed.violation is not None
            else ""
        )
        print(f"mutation {mutation}: {status}{detail}")
        if killed.violation is None:
            survivors += 1
    return 1 if survivors else 0


if __name__ == "__main__":
    raise SystemExit(main())
