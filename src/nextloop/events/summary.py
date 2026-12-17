from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..contracts import (
    EVENT_SCHEMA_VERSION,
    ApprovalItem,
    ApprovalRequest,
    Event,
    EventType,
    InvariantViolation,
    PendingInput,
    TurnOutcome,
    TurnStatus,
)


@dataclass(frozen=True)
class SessionAttach:
    replayed: TurnOutcome | None
    approval_pending: bool
    epoch: int = 0
    last_seq: int = 0
    last_turn: int = 0
    summary: SessionSummary | None = None
    surface: tuple[Event, ...] = ()
    initial_committed: tuple[Event, ...] = ()


@dataclass(frozen=True)
class _Completion:
    turn: int
    step: int
    status: str
    final_message_id: str | None
    error: str | None
    final_content: str | None = None


class SessionSummary:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.last_seq = 0
        self.last_turn = 0
        self.open_turns: set[int] = set()
        self.accepted_inputs: dict[str, str] = {}
        self.pending: dict[str, PendingInput] = {}
        self.approval: ApprovalRequest | None = None
        self.lock_holders: dict[str, set[str]] = {}
        self._approval_completed: set[str] = set()
        self._turn_inputs: dict[int, list[str]] = {}
        self._completions: dict[str, _Completion] = {}
        self._final_inputs: dict[str, list[str]] = {}
        self._final_contents: dict[str, str] = {}
        self._delivery_unknown: dict[str, str | None] = {}

    @classmethod
    def from_events(
        cls, session_id: str, events: Sequence[Event]
    ) -> SessionSummary:
        summary = cls(session_id)
        summary.feed(events)
        return summary

    def feed(self, events: Sequence[Event]) -> bool:
        """Fold events in seq order; True when substantive state changed.

        Advancing ``last_seq``/``last_turn`` alone is not a change: callers
        use the flag to skip rewriting unchanged summary snapshots.
        """
        changed = False
        for event in events:
            if event.seq <= self.last_seq:
                continue
            self.last_seq = event.seq
            self.last_turn = max(self.last_turn, event.turn)
            if self._apply_event(event):
                changed = True
        return changed

    def _apply_event(self, event: Event) -> bool:
        payload = event.payload
        kind = event.event_type
        changed = False
        if kind == EventType.FINAL_MESSAGE:
            key = str(payload["final_message_id"])
            content = str(payload.get("content", ""))
            if self._final_contents.get(key) != content:
                self._final_contents[key] = content
                changed = True
        elif kind == EventType.TURN_START:
            if event.turn not in self.open_turns:
                self.open_turns.add(event.turn)
                changed = True
        elif kind == EventType.TURN_END:
            if event.turn in self.open_turns:
                self.open_turns.discard(event.turn)
                changed = True
            if self._record_turn_end(event):
                changed = True
        elif kind == EventType.INPUT_ACCEPTED:
            input_id = str(payload.get("input_id", ""))
            if input_id:
                content = str(payload.get("content", ""))
                pending = PendingInput(
                    input_id=input_id,
                    turn=event.turn,
                    seq=event.seq,
                    content=content,
                )
                if (
                    self.accepted_inputs.get(input_id) != content
                    or self.pending.get(input_id) != pending
                ):
                    changed = True
                self.accepted_inputs[input_id] = content
                self.pending.pop(input_id, None)
                self.pending[input_id] = pending
        elif kind == EventType.USER_MESSAGE:
            input_id = str(payload.get("input_id", ""))
            if input_id:
                if input_id in self.pending:
                    self.pending.pop(input_id, None)
                    changed = True
                inputs = self._turn_inputs.setdefault(event.turn, [])
                if input_id not in inputs:
                    inputs.append(input_id)
                    changed = True
        elif kind == EventType.APPROVAL_REQUESTED:
            approval = _request_from_payload(payload)
            if self.approval != approval or self._approval_completed:
                changed = True
            self.approval = approval
            self._approval_completed.clear()
        elif self.approval is not None and kind in (
            EventType.APPROVAL_REJECTED,
            EventType.APPROVAL_CANCELLED,
        ):
            if payload.get("approval_id") == self.approval.approval_id:
                self.approval = None
                self._approval_completed.clear()
                changed = True
        elif self.approval is not None and kind == EventType.TOOL_RESULT:
            op = payload.get("operation_id")
            expected = {item.operation_id for item in self.approval.items}
            if op in expected:
                if str(op) not in self._approval_completed:
                    self._approval_completed.add(str(op))
                    changed = True
                if self._approval_completed == expected:
                    self.approval = None
                    self._approval_completed.clear()
                    changed = True
        if kind in (
            EventType.TOOL_RESULT,
            EventType.RECONCILIATION_RESULT,
            EventType.RESOURCE_RELEASED,
        ):
            if self._fold_locks(event):
                changed = True
        elif kind in (EventType.DELIVERY_COMMITTED, EventType.DELIVERY_UNKNOWN):
            final_id = str(payload.get("final_message_id", ""))
            if kind == EventType.DELIVERY_UNKNOWN:
                error = payload.get("error")
                if (
                    final_id not in self._delivery_unknown
                    or self._delivery_unknown[final_id] != error
                ):
                    self._delivery_unknown[final_id] = error
                    changed = True
            elif final_id in self._delivery_unknown:
                self._delivery_unknown.pop(final_id, None)
                changed = True
        return changed

    def _record_turn_end(self, event: Event) -> bool:
        status = str(event.payload.get("status", ""))
        if status not in (
            TurnStatus.SUCCEEDED.value,
            TurnStatus.DELIVERY_UNKNOWN.value,
        ):
            return False
        final_id = event.payload.get("final_message_id")
        final_key = str(final_id) if final_id is not None else None
        completion = _Completion(
            turn=event.turn,
            step=event.step,
            status=status,
            final_message_id=final_key,
            error=event.payload.get("error"),
            final_content=(
                self._final_contents.get(final_key)
                if final_key is not None
                else None
            ),
        )
        inputs = self._turn_inputs.pop(event.turn, ())
        changed = False
        for input_id in inputs:
            if self._completions.get(input_id) != completion:
                self._completions[input_id] = completion
                changed = True
        if final_key is not None and self._final_inputs.get(final_key) != list(
            inputs
        ):
            self._final_inputs[final_key] = list(inputs)
            changed = True
        return changed

    def _fold_locks(self, event: Event) -> bool:
        if event.event_type == EventType.RESOURCE_RELEASED:
            return (
                self.lock_holders.pop(
                    str(event.payload.get("resource", "")), None
                )
                is not None
            )
        outcome = event.payload.get("outcome", {})
        if not isinstance(outcome, dict):
            return False
        holder = str(
            event.payload.get("operation_id")
            or f"{event.turn}:{event.step}:{event.payload.get('call_id')}"
        )
        kind = outcome.get("kind")
        changed = False
        if kind == "uncertain_hanging" or (
            kind == "cancelled" and not outcome.get("settled", False)
        ):
            for resource in outcome.get("resource_locks", ()):
                owners = self.lock_holders.setdefault(str(resource), set())
                if holder not in owners:
                    owners.add(holder)
                    changed = True
        elif kind == "completed":
            for resource in outcome.get("release_resources", ()):
                existing = self.lock_holders.get(str(resource))
                if existing is None or holder not in existing:
                    continue
                existing.discard(holder)
                changed = True
                if not existing:
                    self.lock_holders.pop(str(resource), None)
        return changed

    def copy(self) -> SessionSummary:
        """Independent copy so callers never observe later incremental feeds."""
        clone = SessionSummary(self.session_id)
        clone.last_seq = self.last_seq
        clone.last_turn = self.last_turn
        clone.open_turns = set(self.open_turns)
        clone.accepted_inputs = dict(self.accepted_inputs)
        clone.pending = dict(self.pending)
        clone.approval = self.approval
        clone._approval_completed = set(self._approval_completed)
        clone.lock_holders = {
            key: set(owners) for key, owners in self.lock_holders.items()
        }
        clone._turn_inputs = {
            turn: list(inputs) for turn, inputs in self._turn_inputs.items()
        }
        clone._completions = dict(self._completions)
        clone._final_inputs = {
            key: list(inputs) for key, inputs in self._final_inputs.items()
        }
        clone._final_contents = dict(self._final_contents)
        clone._delivery_unknown = dict(self._delivery_unknown)
        return clone

    def resource_locks(self) -> frozenset[str]:
        return frozenset(
            resource for resource, owners in self.lock_holders.items() if owners
        )

    def pending_inputs(self) -> tuple[PendingInput, ...]:
        return tuple(self.pending.values())

    def check_input(self, input_id: str, content: str) -> None:
        existing = self.accepted_inputs.get(input_id)
        if existing is not None and existing != content:
            raise InvariantViolation("input_id reused with different content")

    def completed_outcome(
        self, input_id: str, content: str
    ) -> TurnOutcome | None:
        self.check_input(input_id, content)
        completion = self._completions.get(input_id)
        if completion is None:
            return None
        status = TurnStatus(completion.status)
        error = completion.error
        if (
            completion.final_message_id is not None
            and completion.final_message_id in self._delivery_unknown
        ):
            status = TurnStatus.DELIVERY_UNKNOWN
            error = self._delivery_unknown[completion.final_message_id]
        return TurnOutcome(
            status=status,
            session_id=self.session_id,
            turn=completion.turn,
            step=completion.step,
            final_message_id=completion.final_message_id,
            error=error,
            content=completion.final_content,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "last_seq": self.last_seq,
            "last_turn": self.last_turn,
            "open_turns": sorted(self.open_turns),
            "accepted_inputs": self.accepted_inputs,
            "pending": [
                {
                    "input_id": p.input_id,
                    "turn": p.turn,
                    "seq": p.seq,
                    "content": p.content,
                }
                for p in self.pending.values()
            ],
            "approval": _approval_to_dict(self.approval),
            "approval_completed": sorted(self._approval_completed),
            "lock_holders": {
                k: sorted(v) for k, v in self.lock_holders.items() if v
            },
            "turn_inputs": {str(k): v for k, v in self._turn_inputs.items()},
            "completions": {
                k: {
                    "turn": c.turn,
                    "step": c.step,
                    "status": c.status,
                    "final_message_id": c.final_message_id,
                    "error": c.error,
                    "final_content": c.final_content,
                }
                for k, c in self._completions.items()
            },
            "delivery_unknown": self._delivery_unknown,
        }

    @classmethod
    def from_dict(
        cls, session_id: str, data: Mapping[str, Any]
    ) -> SessionSummary:
        summary = cls(session_id)
        summary.last_seq = int(data["last_seq"])
        summary.last_turn = int(data["last_turn"])
        summary.open_turns = {int(t) for t in data["open_turns"]}
        summary.accepted_inputs = {
            str(k): str(v) for k, v in data["accepted_inputs"].items()
        }
        summary.pending = {
            str(p["input_id"]): PendingInput(
                input_id=str(p["input_id"]),
                turn=int(p["turn"]),
                seq=int(p["seq"]),
                content=str(p["content"]),
            )
            for p in data["pending"]
        }
        raw_approval = data["approval"]
        summary.approval = (
            _request_from_payload(raw_approval) if raw_approval else None
        )
        summary._approval_completed = {
            str(op) for op in data["approval_completed"]
        }
        summary.lock_holders = {
            str(k): {str(op) for op in v}
            for k, v in data["lock_holders"].items()
        }
        summary._turn_inputs = {
            int(k): [str(i) for i in v] for k, v in data["turn_inputs"].items()
        }
        summary._completions = {
            str(k): _Completion(
                turn=int(c["turn"]),
                step=int(c["step"]),
                status=str(c["status"]),
                final_message_id=c["final_message_id"],
                error=c["error"],
                final_content=c.get("final_content"),
            )
            for k, c in data["completions"].items()
        }
        summary._delivery_unknown = {
            str(k): v for k, v in data["delivery_unknown"].items()
        }
        for input_id, completion in summary._completions.items():
            if completion.final_message_id is not None:
                summary._final_inputs.setdefault(
                    completion.final_message_id, []
                ).append(input_id)
                if completion.final_content is not None:
                    summary._final_contents[completion.final_message_id] = (
                        completion.final_content
                    )
        return summary


def _request_from_payload(payload: Mapping[str, Any]) -> ApprovalRequest:
    return ApprovalRequest(
        approval_id=str(payload["approval_id"]),
        origin_turn=int(payload["origin_turn"]),
        origin_step=int(payload["origin_step"]),
        expires_at=payload.get("expires_at"),
        items=tuple(
            ApprovalItem(
                operation_id=str(item["operation_id"]),
                call_id=str(item["call_id"]),
                name=str(item["name"]),
                canonical_arguments=str(item["arguments"]),
                policy_version=str(item["policy_version"]),
                schema_version=str(
                    item.get("schema_version", EVENT_SCHEMA_VERSION)
                ),
            )
            for item in payload["items"]
        ),
    )


def _approval_to_dict(request: ApprovalRequest | None) -> dict[str, Any] | None:
    if request is None:
        return None
    return {
        "approval_id": request.approval_id,
        "origin_turn": request.origin_turn,
        "origin_step": request.origin_step,
        "expires_at": request.expires_at,
        "items": [
            {
                "operation_id": item.operation_id,
                "call_id": item.call_id,
                "name": item.name,
                "arguments": item.canonical_arguments,
                "policy_version": item.policy_version,
                "schema_version": item.schema_version,
            }
            for item in request.items
        ],
    }
