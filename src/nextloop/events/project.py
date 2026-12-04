from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from ..contracts import (
    CandidateRequest,
    CapacityError,
    Event,
    EventType,
    InvariantViolation,
    LoopConfig,
    Message,
    ModelUsage,
    NewEvent,
    PendingInput,
    SurfaceOp,
    ToolSpec,
    canonical_message_data,
    merge_parameters,
)
from ..contracts import (
    canonical_json_bytes as _canonical_json_bytes,
)
from .codec import fold_projection_facts, is_surface_event, message_from_data
from .codec import message_to_data as message_to_data


def usage_to_data(usage: ModelUsage | None) -> dict[str, Any] | None:
    if usage is None:
        return None
    return {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cached_input_tokens": usage.cached_input_tokens,
    }


@dataclass(frozen=True)
class Projection:
    request: CandidateRequest
    compaction_reason: str | None
    working_context: Message | None


def make_working_context_message(
    content: str, *, scope: Literal["turn", "session"] = "turn"
) -> Message:
    if scope not in ("turn", "session"):
        raise ValueError("WorkingContext scope must be 'turn' or 'session'")
    stripped_content = content.strip()
    if not stripped_content:
        raise ValueError("WorkingContext content must be non-empty")
    return Message(
        role="user",
        content=f"[WorkingContext · {scope}]\n{stripped_content}",
        provider_data={"working_context": {"action": "set", "scope": scope}},
    )


def make_clear_working_context_message(
    *, scope: Literal["turn", "session"] = "turn"
) -> Message:
    if scope not in ("turn", "session"):
        raise ValueError("WorkingContext scope must be 'turn' or 'session'")
    return Message(
        role="user",
        content=f"[WorkingContext cleared · {scope}]",
        provider_data={"working_context": {"action": "clear", "scope": scope}},
    )


def latest_working_context(events: Sequence[Event]) -> Message | None:
    return fold_projection_facts(events).working_context


def _capacity_reason(request_bytes: int, config: LoopConfig) -> str | None:
    estimated_input = max(1, (request_bytes + 3) // 4)
    if estimated_input >= config.context_window * 0.75:
        return "input_threshold_75_percent"
    if estimated_input + config.output_reserve > config.context_window:
        return "input_output_capacity"
    return None


# bits:explain(BCS003): event projection; split risks parity; keep hot path
def project_events(
    events: Sequence[Event],
    *,
    session_id: str,
    turn: int,
    step: int,
    config: LoopConfig,
    tools: Sequence[ToolSpec],
    extra_messages: Sequence[Message] = (),
) -> Projection:
    facts = fold_projection_facts(events)
    rejected_steps = facts.rejected_steps
    pending = [
        Message(role="user", content=item.content) for item in facts.pending
    ]
    approval_result_seq = facts.approval_result_seq
    injected = False
    messages = [Message(role="system", content=config.system_prompt)]
    messages.extend(config.bootstrap_messages)
    for event in events:
        if (
            not injected
            and approval_result_seq == 0
            and event.event_type == EventType.USER_MESSAGE
            and event.turn == turn
            and event.step == 1
        ):
            messages.extend(pending)
            injected = True
        if event.event_type == EventType.COMPACTION:
            messages.append(
                Message(
                    role="user",
                    content="[Task summary]\n" + str(event.payload["summary"]),
                )
            )
        elif event.event_type in (
            EventType.USER_MESSAGE,
            EventType.ASSISTANT_MESSAGE,
            EventType.TOOL_RESULT,
            EventType.RECONCILIATION_RESULT,
        ):
            message = message_from_data(event.payload["message"])
            if (
                event.event_type == EventType.ASSISTANT_MESSAGE
                and (event.turn, event.step) in rejected_steps
            ):
                if not message.content:
                    continue
                message = Message(
                    role=message.role,
                    content=message.content,
                    provider_data=message.provider_data,
                )
            messages.append(message)
            if not injected and event.seq == approval_result_seq:
                messages.extend(pending)
                injected = True
    if not injected:
        messages.extend(pending)
    messages.extend(extra_messages)
    request = CandidateRequest(
        session_id=session_id,
        turn=turn,
        step=step,
        messages=tuple(messages),
        tools=tuple(tools),
        parameters=merge_parameters(config.parameters),
    )
    reason = _capacity_reason(len(request.canonical_bytes()), config)
    return Projection(
        request=request,
        compaction_reason=reason,
        working_context=facts.working_context,
    )


def _message_slot(message: Message) -> tuple[Message, bytes]:
    return message, _canonical_json_bytes(canonical_message_data(message))


class ProjectionState:
    def __init__(
        self,
        *,
        session_id: str,
        config: LoopConfig,
        tools: Sequence[ToolSpec],
        turn: int = 1,
    ) -> None:
        self.session_id = session_id
        self.config = config
        self.tools = tuple(tools)
        self._turn = turn
        self._parameters = merge_parameters(config.parameters)
        self._head = tuple(
            _message_slot(message)
            for message in (
                Message(role="system", content=config.system_prompt),
                *config.bootstrap_messages,
            )
        )
        self._tools_json = self._encode_tools(self.tools)
        self._last_seq = 0
        self._tombstones = 0
        self._clear_epoch()

    @staticmethod
    def _encode_tools(tools: Sequence[ToolSpec]) -> bytes:
        return b",".join(
            _canonical_json_bytes(
                {
                    "name": t.name,
                    "description": t.description,
                    "parameters": dict(t.parameters),
                }
            )
            for t in tools
        )

    def _clear_epoch(self) -> None:
        self._slots: list[tuple[Message, bytes] | None] = []
        self._assistant_slots: dict[tuple[int, int], int] = {}
        self._rejected_steps: set[tuple[int, int]] = set()
        self._pending: dict[str, PendingInput] = {}
        self._approval_slot_end: int | None = None
        self._first_user_slot: int | None = None
        self._working_context: Message | None = None
        self._tombstones = 0

    def seed(self, events: Sequence[Event]) -> None:
        self._last_seq = 0
        self._clear_epoch()
        self.feed(events)

    def feed(self, events: Sequence[Event]) -> None:
        for event in events:
            if event.seq <= self._last_seq:
                continue
            self._last_seq = event.seq
            if event.surface_op == SurfaceOp.EPOCH:
                self._clear_epoch()
                self._append_message(event)
            elif is_surface_event(event.event_type, event.surface_op):
                self._fold_surface(event)

    def _fold_surface(self, event: Event) -> None:
        if event.event_type == EventType.INPUT_ACCEPTED:
            input_id = str(event.payload.get("input_id", ""))
            if input_id:
                self._pending.pop(input_id, None)
                self._pending[input_id] = PendingInput(
                    input_id=input_id,
                    turn=event.turn,
                    seq=event.seq,
                    content=str(event.payload.get("content", "")),
                )
            return
        if event.event_type == EventType.TOOL_BATCH_REJECTED:
            key = (event.turn, event.step)
            self._rejected_steps.add(key)
            slot_index = self._assistant_slots.pop(key, None)
            if slot_index is not None:
                slot = self._slots[slot_index]
                if slot is not None:
                    message = slot[0]
                    if not message.content:
                        self._slots[slot_index] = None
                        self._tombstones += 1
                    else:
                        self._slots[slot_index] = _message_slot(
                            Message(
                                role=message.role,
                                content=message.content,
                                provider_data=message.provider_data,
                            )
                        )
            return
        if event.event_type == EventType.USER_MESSAGE:
            input_id = str(event.payload.get("input_id", ""))
            if input_id:
                self._pending.pop(input_id, None)
            marker = event.payload.get("working_context")
            if isinstance(marker, dict):
                action = marker.get("action")
                if action == "set":
                    self._working_context = message_from_data(
                        event.payload["message"]
                    )
                elif action in ("clear", "expired"):
                    self._working_context = None
        self._append_message(event)

    def _append_message(self, event: Event) -> None:
        if (
            self._first_user_slot is None
            and event.event_type == EventType.USER_MESSAGE
            and event.turn == self._turn
            and event.step == 1
        ):
            self._first_user_slot = len(self._slots)
        if event.event_type == EventType.COMPACTION:
            slot = _message_slot(
                Message(
                    role="user",
                    content="[Task summary]\n" + str(event.payload["summary"]),
                )
            )
        elif event.event_type in (
            EventType.USER_MESSAGE,
            EventType.ASSISTANT_MESSAGE,
            EventType.TOOL_RESULT,
            EventType.RECONCILIATION_RESULT,
        ):
            message = message_from_data(event.payload["message"])
            if event.event_type == EventType.ASSISTANT_MESSAGE:
                if (event.turn, event.step) in self._rejected_steps:
                    if not message.content:
                        return
                    message = Message(
                        role=message.role,
                        content=message.content,
                        provider_data=message.provider_data,
                    )
                else:
                    self._assistant_slots[(event.turn, event.step)] = len(
                        self._slots
                    )
            slot = _message_slot(message)
        else:
            return
        self._slots.append(slot)
        if (
            event.event_type == EventType.TOOL_RESULT
            and event.payload.get("origin_kind") == "approval"
        ):
            self._approval_slot_end = len(self._slots)

    def project(
        self,
        *,
        turn: int,
        step: int,
        extra_messages: Sequence[Message] = (),
        tools: Sequence[ToolSpec] | None = None,
    ) -> Projection:
        self._turn = turn
        if tools is not None and tuple(tools) != self.tools:
            self.tools = tuple(tools)
            self._tools_json = self._encode_tools(self.tools)
        if self._approval_slot_end is not None:
            inject_at = self._approval_slot_end
        elif self._first_user_slot is not None:
            inject_at = self._first_user_slot
        else:
            inject_at = len(self._slots)
        before: list[tuple[Message, bytes]]
        after: list[tuple[Message, bytes]]
        if self._tombstones:
            before = [s for s in self._slots[:inject_at] if s is not None]
            after = [s for s in self._slots[inject_at:] if s is not None]
        else:
            before = [s for s in self._slots[:inject_at] if s is not None]
            after = [s for s in self._slots[inject_at:] if s is not None]
        pending_slots = [
            _message_slot(Message(role="user", content=item.content))
            for item in self._pending.values()
        ]
        combined = [
            *self._head,
            *before,
            *pending_slots,
            *after,
            *(_message_slot(message) for message in extra_messages),
        ]
        canonical = (
            b'{"messages":['
            + b",".join(raw for _, raw in combined)
            + b'],"tools":['
            + self._tools_json
            + b"]}"
        )
        request = CandidateRequest(
            session_id=self.session_id,
            turn=turn,
            step=step,
            messages=tuple(message for message, _ in combined),
            tools=self.tools,
            parameters=self._parameters,
        )
        object.__setattr__(request, "_canonical_bytes_cache", canonical)
        return Projection(
            request=request,
            compaction_reason=_capacity_reason(len(canonical), self.config),
            working_context=self._working_context,
        )


def make_compaction_request(
    projection: Projection, config: LoopConfig
) -> CandidateRequest:
    if not config.compaction_prompt.strip():
        raise CapacityError(
            "Compaction is required but compaction_prompt is empty"
        )
    request = projection.request
    return CandidateRequest(
        session_id=request.session_id,
        turn=request.turn,
        step=request.step,
        messages=(
            Message(role="system", content=config.compaction_prompt),
            *config.bootstrap_messages,
            *request.messages[1 + len(config.bootstrap_messages) :],
        ),
        tools=(),
        parameters=merge_parameters(
            config.parameters, config.compaction_parameters
        ),
    )


def _message_bytes(message: Message) -> int:
    return len(_canonical_json_bytes(message_to_data(message)))


def valid_compaction(
    summary: str, projection: Projection, *, bootstrap_count: int = 0
) -> bool:
    stripped_summary = summary.strip()
    if not stripped_summary:
        return False
    replaced = projection.request.messages[1 + bootstrap_count :]
    before_bytes = sum(_message_bytes(message) for message in replaced)
    retained = (
        Message(role="user", content="[Task summary]\n" + stripped_summary),
    ) + (
        (projection.working_context,)
        if projection.working_context is not None
        else ()
    )
    after_bytes = sum(_message_bytes(message) for message in retained)
    return after_bytes < before_bytes


def _require_paired_tool_intents(events: Sequence[Event]) -> None:
    rejected = {
        (event.turn, event.step)
        for event in events
        if event.event_type == EventType.TOOL_BATCH_REJECTED
    }
    result_operations = {
        str(event.payload.get("operation_id"))
        for event in events
        if event.event_type == EventType.TOOL_RESULT
        and event.payload.get("operation_id")
    }
    result_coordinates = {
        (event.turn, event.step, str(event.payload.get("call_id")))
        for event in events
        if event.event_type == EventType.TOOL_RESULT
    }
    for event in events:
        if (
            event.event_type != EventType.ASSISTANT_MESSAGE
            or (event.turn, event.step) in rejected
        ):
            continue
        for call in event.payload["message"].get("tool_calls", ()):
            operation_id = call.get("operation_id")
            if operation_id and str(operation_id) in result_operations:
                continue
            coordinate = (event.turn, event.step, str(call["call_id"]))
            if coordinate not in result_coordinates:
                raise InvariantViolation(
                    "Cannot compact across an unresolved Tool Intent"
                )


def compaction_events(
    summary: str,
    surface_events: Sequence[Event],
    *,
    turn: int,
    step: int,
) -> tuple[NewEvent, ...]:
    _require_paired_tool_intents(surface_events)
    events = [
        NewEvent(
            event_type=EventType.COMPACTION,
            turn=turn,
            step=step,
            surface_op=SurfaceOp.EPOCH,
            payload={
                "summary": summary.strip(),
                "source_seqs": (
                    [[surface_events[0].seq, surface_events[-1].seq]]
                    if surface_events
                    else []
                ),
            },
        )
    ]
    working_context = latest_working_context(surface_events)
    if working_context is not None:
        marker = working_context.provider_data.get(
            "working_context", {"action": "set", "scope": "session"}
        )
        events.append(
            NewEvent(
                event_type=EventType.USER_MESSAGE,
                turn=turn,
                step=step,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "message": message_to_data(working_context),
                    "working_context": marker,
                },
            )
        )
    return tuple(events)
