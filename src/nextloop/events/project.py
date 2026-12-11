from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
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

_FOLD_PREVIEW_CHARS = 256
_FOLD_ERROR_MAX_BYTES = 32 * 1024
_FOLD_STEP_CHECKPOINT = 24
_LEDGER_HEADING = "[Constraint ledger]"
_SUMMARY_HEADING = "[Task summary]"
_LEDGER_RE = re.compile(
    r"(?:\[Constraint ledger\]|\[Ledger\]|【?持久约束台账】?)"
    r"\s*[:：]?\s*\n?",
    re.IGNORECASE,
)
_SUMMARY_RE = re.compile(
    r"(?:\[Task summary\]|\[Summary\]|【?任务状态快照】?)"
    r"\s*[:：]?\s*\n?",
    re.IGNORECASE,
)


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


def latest_ledger(events: Sequence[Event]) -> str | None:
    for event in reversed(events):
        if event.event_type != EventType.COMPACTION:
            continue
        ledger = event.payload.get("ledger")
        if isinstance(ledger, str) and ledger.strip():
            return ledger.strip()
    return None


def compaction_message(payload: Mapping[str, Any]) -> Message:
    summary = str(payload["summary"])
    ledger = payload.get("ledger")
    content = f"{_SUMMARY_HEADING}\n{summary}"
    if isinstance(ledger, str) and ledger.strip():
        content = f"{_LEDGER_HEADING}\n{ledger.strip()}\n\n{content}"
    return Message(role="user", content=content)


def tool_result_fold_watermarks(
    turn: int, step: int, config: LoopConfig
) -> tuple[int, int]:
    interval = max(1, config.tool_result_fold_interval_turns)
    turn_watermark = (
        ((turn - 1) // interval) * interval
        - config.tool_result_fold_keep_turns
        + 1
    )
    step_watermark = (
        ((step - 1) // _FOLD_STEP_CHECKPOINT) * _FOLD_STEP_CHECKPOINT
        - config.tool_result_fold_keep_steps // 2
    )
    return turn_watermark, step_watermark


def _int_payload(payload: Mapping[str, Any], key: str) -> int:
    value = payload.get(key)
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return 0


def _is_error_result(event: Event, content: str) -> bool:
    outcome = event.payload.get("outcome")
    if isinstance(outcome, Mapping) and outcome.get("is_error"):
        return True
    return content.startswith("[tool error]")


def _foldable_result_size(event: Event, fold_bytes: int) -> int:
    if fold_bytes <= 0 or event.event_type != EventType.TOOL_RESULT:
        return 0
    if event.payload.get("origin_kind") == "approval":
        return 0
    raw = event.payload.get("message", {})
    content = str(raw.get("content", "")) if isinstance(raw, Mapping) else ""
    total = len(content.encode("utf-8"))
    if total <= fold_bytes:
        return 0
    if _is_error_result(event, content) and total <= _FOLD_ERROR_MAX_BYTES:
        return 0
    return total


def _advance_watermark(
    coord_bytes: Mapping[int, int],
    checkpoints: int,
    stride: int,
    offset: int,
    min_savings: int,
) -> int:
    effective = offset
    if checkpoints <= 0:
        return effective
    ordered = sorted(coord_bytes.items())
    index = 0
    accrued = 0
    for k in range(1, checkpoints + 1):
        candidate = k * stride + offset
        while index < len(ordered) and ordered[index][0] < candidate:
            accrued += ordered[index][1]
            index += 1
        if accrued >= min_savings:
            effective = candidate
            accrued = 0
    return effective


def _watermarks_from_bytes(
    turn_bytes: Mapping[int, int],
    step_bytes: Mapping[int, int],
    turn: int,
    step: int,
    config: LoopConfig,
) -> tuple[int, int]:
    interval = max(1, config.tool_result_fold_interval_turns)
    min_savings = config.tool_result_fold_min_savings_bytes
    turn_wm = _advance_watermark(
        turn_bytes,
        (max(1, turn) - 1) // interval,
        interval,
        -config.tool_result_fold_keep_turns + 1,
        min_savings,
    )
    step_wm = _advance_watermark(
        step_bytes,
        (max(1, step) - 1) // _FOLD_STEP_CHECKPOINT,
        _FOLD_STEP_CHECKPOINT,
        -(config.tool_result_fold_keep_steps // 2),
        min_savings,
    )
    return turn_wm, step_wm


def effective_fold_watermarks(
    events: Sequence[Event], turn: int, step: int, config: LoopConfig
) -> tuple[int, int]:
    raw_turn_wm, raw_step_wm = tool_result_fold_watermarks(turn, step, config)
    fold_bytes = config.tool_result_fold_bytes
    if fold_bytes <= 0 or config.tool_result_fold_min_savings_bytes <= 0:
        return raw_turn_wm, raw_step_wm
    turn_bytes: dict[int, int] = {}
    step_bytes: dict[int, int] = {}
    for event in events:
        size = _foldable_result_size(event, fold_bytes)
        if size <= 0:
            continue
        if event.turn < turn:
            turn_bytes[event.turn] = turn_bytes.get(event.turn, 0) + size
        elif event.turn == turn:
            step_bytes[event.step] = step_bytes.get(event.step, 0) + size
    return _watermarks_from_bytes(turn_bytes, step_bytes, turn, step, config)


def fold_tool_result_message(
    event: Event,
    message: Message,
    *,
    turn: int,
    step: int,
    config: LoopConfig,
    turn_watermark: int | None = None,
    step_watermark: int | None = None,
    epoch_fold_before_seq: int = 0,
    epoch_fold_keep_steps: int | None = None,
    epoch_emergency_fold: bool = False,
) -> Message:
    if event.payload.get("origin_kind") == "approval":
        return message
    fold_bytes = config.tool_result_fold_bytes
    if fold_bytes <= 0 and epoch_fold_before_seq <= 0:
        return message
    if turn_watermark is None or step_watermark is None:
        turn_watermark, step_watermark = tool_result_fold_watermarks(
            turn, step, config
        )
    older = event.turn < turn_watermark or (
        event.turn == turn and event.step < step_watermark
    )
    keep_steps = (
        config.compaction_keep_recent_steps
        if epoch_fold_keep_steps is None
        else max(1, epoch_fold_keep_steps)
    )
    protected = (
        event.turn == turn and event.step >= step - max(1, keep_steps) + 1
    )
    by_epoch = (
        epoch_fold_before_seq > 0
        and event.seq < epoch_fold_before_seq
        and not protected
    )
    if not older and not by_epoch:
        return message
    content = message.content
    total = len(content.encode("utf-8"))
    emergency = by_epoch and epoch_emergency_fold
    threshold = 1024 if emergency else (fold_bytes if fold_bytes > 0 else 4000)
    if total <= threshold:
        return message
    if (
        not emergency
        and _is_error_result(event, content)
        and total <= _FOLD_ERROR_MAX_BYTES
    ):
        return message
    head = content[:_FOLD_PREVIEW_CHARS]
    tail = content[-_FOLD_PREVIEW_CHARS:]
    preview_bytes = len(head.encode("utf-8")) + len(tail.encode("utf-8"))
    omitted = max(0, total - preview_bytes)
    tool_name = message.name or str(event.payload.get("name") or "tool")
    stub = (
        f"[Folded tool result: event_id={event.event_id} "
        f"tool={tool_name} total_bytes={total}]\n"
        f"{head}\n[... {omitted} bytes folded ...]\n{tail}\n"
        f'[call read_tool_result(event_id="{event.event_id}", '
        "offset=0, limit=4096) to retrieve exact content]"
    )
    return Message(
        role=message.role,
        content=stub,
        tool_calls=message.tool_calls,
        tool_call_id=message.tool_call_id,
        name=message.name,
        provider_data=message.provider_data,
    )


def soft_capacity_reason(request_bytes: int, config: LoopConfig) -> str | None:
    if config.compaction_soft_ratio <= 0:
        return None
    ratio_tokens = config.context_window * config.compaction_soft_ratio
    floor_tokens = 0.0
    if config.compaction_soft_min_tokens > 0:
        floor_tokens = min(
            config.context_window * 0.70, config.compaction_soft_min_tokens
        )
    estimated_input = max(1, (request_bytes + 3) // 4)
    if estimated_input >= max(ratio_tokens, floor_tokens):
        return "input_soft_threshold"
    return None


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
    epoch_fold_before_seq = 0
    epoch_fold_keep_steps: int | None = None
    epoch_emergency_fold = False
    turn_wm, step_wm = effective_fold_watermarks(events, turn, step, config)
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
            epoch_fold_before_seq = _int_payload(
                event.payload, "fold_before_seq"
            )
            raw_keep = event.payload.get("fold_keep_steps")
            epoch_fold_keep_steps = (
                _int_payload(event.payload, "fold_keep_steps")
                if isinstance(raw_keep, int) and not isinstance(raw_keep, bool)
                else None
            )
            epoch_emergency_fold = event.payload.get("emergency_fold") is True
            messages.append(compaction_message(event.payload))
        elif event.event_type in (
            EventType.USER_MESSAGE,
            EventType.ASSISTANT_MESSAGE,
            EventType.TOOL_RESULT,
            EventType.RECONCILIATION_RESULT,
        ):
            message = message_from_data(event.payload["message"])
            if event.event_type == EventType.TOOL_RESULT:
                message = fold_tool_result_message(
                    event,
                    message,
                    turn=turn,
                    step=step,
                    config=config,
                    turn_watermark=turn_wm,
                    step_watermark=step_wm,
                    epoch_fold_before_seq=epoch_fold_before_seq,
                    epoch_fold_keep_steps=epoch_fold_keep_steps,
                    epoch_emergency_fold=epoch_emergency_fold,
                )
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
        self._slot_events: list[Event | None] = []
        self._fold_coord_bytes: dict[tuple[int, int], int] = {}
        self._fold_state: tuple[int, int, int, int, int] | None = None
        self._epoch_fold_before_seq = 0
        self._epoch_fold_keep_steps: int | None = None
        self._epoch_emergency_fold = False
        self._assistant_slots: dict[tuple[int, int], int] = {}
        self._rejected_steps: set[tuple[int, int]] = set()
        self._pending: dict[str, PendingInput] = {}
        self._approval_slot_end: int | None = None
        self._first_user_slot: int | None = None
        self._working_context: Message | None = None
        self._tombstones = 0

    def seed(self, events: Sequence[Event]) -> None:
        self._clear_epoch()
        last_seq = 0
        for event in events:
            last_seq = max(last_seq, event.seq)
            if event.surface_op == SurfaceOp.EPOCH:
                self._clear_epoch()
                self._append_message(event)
            elif is_surface_event(event.event_type, event.surface_op):
                self._fold_surface(event)
        self._last_seq = last_seq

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
        foldable = (
            self.config.tool_result_fold_bytes > 0
            or self._epoch_fold_before_seq > 0
        )
        slot_event: Event | None = None
        if (
            self._first_user_slot is None
            and event.event_type == EventType.USER_MESSAGE
            and event.turn == self._turn
            and event.step == 1
        ):
            self._first_user_slot = len(self._slots)
        if event.event_type == EventType.COMPACTION:
            self._epoch_fold_before_seq = _int_payload(
                event.payload, "fold_before_seq"
            )
            raw_keep = event.payload.get("fold_keep_steps")
            self._epoch_fold_keep_steps = (
                _int_payload(event.payload, "fold_keep_steps")
                if isinstance(raw_keep, int) and not isinstance(raw_keep, bool)
                else None
            )
            self._epoch_emergency_fold = (
                event.payload.get("emergency_fold") is True
            )
            foldable = foldable or self._epoch_fold_before_seq > 0
            slot = _message_slot(compaction_message(event.payload))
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
            elif event.event_type == EventType.TOOL_RESULT and foldable:
                slot_event = event
                if self.config.tool_result_fold_min_savings_bytes > 0:
                    size = _foldable_result_size(
                        event, self.config.tool_result_fold_bytes
                    )
                    if size > 0:
                        coord = (event.turn, event.step)
                        self._fold_coord_bytes[coord] = (
                            self._fold_coord_bytes.get(coord, 0) + size
                        )
            slot = _message_slot(message)
        else:
            return
        self._slots.append(slot)
        self._slot_events.append(slot_event)
        if (
            event.event_type == EventType.TOOL_RESULT
            and event.payload.get("origin_kind") == "approval"
        ):
            self._approval_slot_end = len(self._slots)

    def _effective_watermarks(self, turn: int, step: int) -> tuple[int, int]:
        if self.config.tool_result_fold_bytes <= 0:
            return 0, 0
        if self.config.tool_result_fold_min_savings_bytes <= 0:
            return tool_result_fold_watermarks(turn, step, self.config)
        turn_bytes: dict[int, int] = {}
        step_bytes: dict[int, int] = {}
        for (ev_turn, ev_step), size in self._fold_coord_bytes.items():
            if ev_turn < turn:
                turn_bytes[ev_turn] = turn_bytes.get(ev_turn, 0) + size
            elif ev_turn == turn:
                step_bytes[ev_step] = step_bytes.get(ev_step, 0) + size
        return _watermarks_from_bytes(
            turn_bytes, step_bytes, turn, step, self.config
        )

    def _sync_folds(self, turn: int, step: int) -> None:
        if not self._slot_events:
            return
        turn_wm, step_wm = self._effective_watermarks(turn, step)
        state = (
            turn_wm,
            step_wm,
            self._epoch_fold_before_seq,
            self._epoch_fold_keep_steps or 0,
            int(self._epoch_emergency_fold),
        )
        if state == self._fold_state:
            return
        self._fold_state = state
        for index, event in enumerate(self._slot_events):
            if event is None:
                continue
            message = message_from_data(event.payload["message"])
            folded = fold_tool_result_message(
                event,
                message,
                turn=turn,
                step=step,
                config=self.config,
                turn_watermark=turn_wm,
                step_watermark=step_wm,
                epoch_fold_before_seq=self._epoch_fold_before_seq,
                epoch_fold_keep_steps=self._epoch_fold_keep_steps,
                epoch_emergency_fold=self._epoch_emergency_fold,
            )
            self._slots[index] = _message_slot(folded)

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
        self._sync_folds(turn, step)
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


def _ledger_compaction_prompt(base: str, prior_ledger: str | None) -> str:
    parts = [
        base,
        "Output exactly two sections in order:\n"
        f"{_LEDGER_HEADING}\n"
        "<durable user constraints, corrections, and unresolved conditions; "
        "keep still-active entries verbatim, one per line>\n"
        f"{_SUMMARY_HEADING}\n"
        "<compact task state for continuation>",
    ]
    if prior_ledger:
        parts.append(
            "Existing constraint ledger (preserve every still-active "
            f"constraint):\n{_LEDGER_HEADING}\n{prior_ledger}"
        )
    return "\n\n".join(parts)


def make_compaction_request(
    projection: Projection,
    config: LoopConfig,
    *,
    prior_ledger: str | None = None,
) -> CandidateRequest:
    if not config.compaction_prompt.strip():
        raise CapacityError(
            "Compaction is required but compaction_prompt is empty"
        )
    request = projection.request
    prompt = config.compaction_prompt.strip()
    if config.compaction_ledger_enabled:
        prompt = _ledger_compaction_prompt(prompt, prior_ledger)
    return CandidateRequest(
        session_id=request.session_id,
        turn=request.turn,
        step=request.step,
        messages=(
            *request.messages,
            Message(role="user", content=prompt),
        ),
        tools=request.tools,
        parameters=merge_parameters(
            request.parameters, config.compaction_parameters
        ),
    )


def parse_compaction_output(
    raw: str, *, prior_ledger: str | None = None
) -> tuple[str, str | None]:
    text = raw.strip()
    ledger_match = _LEDGER_RE.search(text)
    summary_match = _SUMMARY_RE.search(text)
    ledger: str | None = None
    summary = text
    if ledger_match and summary_match:
        if ledger_match.start() < summary_match.start():
            ledger = text[ledger_match.end() : summary_match.start()].strip()
            summary = text[summary_match.end() :].strip()
        else:
            summary = text[summary_match.end() : ledger_match.start()].strip()
            ledger = text[ledger_match.end() :].strip()
    elif summary_match:
        summary = text[summary_match.end() :].strip()
    elif ledger_match:
        ledger = text[ledger_match.end() :].strip()
        summary = ""
    if not ledger and prior_ledger:
        ledger = prior_ledger
    return summary, ledger


def _message_bytes(message: Message) -> int:
    return len(_canonical_json_bytes(message_to_data(message)))


def projected_messages_bytes(
    projection: Projection, bootstrap_count: int = 0
) -> int:
    return sum(
        _message_bytes(m)
        for m in projection.request.messages[1 + bootstrap_count :]
    )


def soft_min_head_bytes(config: LoopConfig) -> float:
    window_floor = config.context_window * 0.15 * 4
    if config.compaction_soft_min_tokens <= 0:
        return window_floor
    return min(window_floor, config.compaction_soft_min_tokens * 2)


def valid_compaction(
    summary: str,
    projection: Projection,
    *,
    bootstrap_count: int = 0,
    ledger: str | None = None,
) -> bool:
    stripped_summary = summary.strip()
    if not stripped_summary:
        return False
    replaced = projection.request.messages[1 + bootstrap_count :]
    before_bytes = sum(_message_bytes(message) for message in replaced)
    retained = (
        compaction_message({"summary": stripped_summary, "ledger": ledger}),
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


def _is_user_turn_message(event: Event) -> bool:
    return (
        event.event_type == EventType.USER_MESSAGE
        and bool(event.payload.get("input_id"))
        and not event.payload.get("working_context")
    )


def _paired_split(head: Sequence[Event], tail: Sequence[Event]) -> bool:
    if not head or not tail:
        return False
    try:
        _require_paired_tool_intents(head)
        _require_paired_tool_intents(tail)
    except InvariantViolation:
        return False
    tail_ops = {
        str(call["operation_id"])
        for e in tail
        if e.event_type == EventType.ASSISTANT_MESSAGE
        for call in e.payload["message"].get("tool_calls", ())
        if call.get("operation_id")
    }
    tail_coords = {
        (e.turn, e.step, str(call["call_id"]))
        for e in tail
        if e.event_type == EventType.ASSISTANT_MESSAGE
        for call in e.payload["message"].get("tool_calls", ())
    }
    for e in tail:
        if e.event_type != EventType.TOOL_RESULT:
            continue
        op = e.payload.get("operation_id")
        if op and str(op) in tail_ops:
            continue
        coord = (
            int(e.payload.get("origin_turn", e.turn)),
            int(e.payload.get("origin_step", e.step)),
            str(e.payload.get("call_id")),
        )
        if coord not in tail_coords:
            return False
    head_consumed = {
        str(e.payload["input_id"])
        for e in head
        if e.event_type == EventType.USER_MESSAGE and e.payload.get("input_id")
    }
    return not any(
        e.event_type == EventType.INPUT_ACCEPTED
        and e.payload.get("input_id")
        and str(e.payload["input_id"]) not in head_consumed
        for e in head
    )


def _valid_cut(events: Sequence[Event], idx: int) -> bool:
    if idx <= 0 or idx >= len(events):
        return False
    head = events[:idx]
    if not any(e.surface_op != SurfaceOp.EPOCH for e in head):
        return False
    return _paired_split(head, events[idx:])


def _boundary_index(
    events: Sequence[Event], turn: int, step: int
) -> int | None:
    return next(
        (
            i
            for i, e in enumerate(events)
            if e.surface_op != SurfaceOp.EPOCH
            and (e.turn, e.step) >= (turn, step)
        ),
        None,
    )


def _cut_candidates(
    events: Sequence[Event],
    current_turn: int,
    keep_recent_turns: int,
    keep_recent_steps: int,
) -> list[int]:
    candidates: list[int] = []
    hist_turns = sorted(
        {
            e.turn
            for e in events
            if e.surface_op != SurfaceOp.EPOCH
            and _is_user_turn_message(e)
            and e.turn < current_turn
        }
    )
    turn_boundaries = [*hist_turns[1:], current_turn]
    for count in range(len(hist_turns) - keep_recent_turns, 0, -1):
        boundary_turn = turn_boundaries[count - 1]
        idx = _boundary_index(events, boundary_turn, 0)
        if idx is not None:
            candidates.append(idx)
    steps = sorted(
        {
            e.step
            for e in events
            if e.surface_op != SurfaceOp.EPOCH
            and e.turn == current_turn
            and e.step >= 1
        }
    )
    step_boundaries = [*steps[1:], steps[-1]] if steps else []
    for count in range(len(steps) - keep_recent_steps, 0, -1):
        idx = _boundary_index(events, current_turn, step_boundaries[count - 1])
        if idx is not None:
            candidates.append(idx)
    return candidates


def select_compaction_cut(
    surface: Sequence[Event],
    current_turn: int,
    keep_recent_turns: int,
    keep_recent_steps: int,
) -> int | None:
    if keep_recent_turns < 2:
        return None
    events = [
        e for e in surface if is_surface_event(e.event_type, e.surface_op)
    ]
    for idx in _cut_candidates(
        events, current_turn, keep_recent_turns, max(1, keep_recent_steps)
    ):
        if _valid_cut(events, idx):
            return events[idx - 1].seq
    return None


def split_surface_at_cut(
    surface: Sequence[Event], cut_seq: int
) -> tuple[list[Event], list[Event]]:
    for idx, event in enumerate(surface):
        if event.seq == cut_seq and event.surface_op != SurfaceOp.EPOCH:
            return list(surface[: idx + 1]), list(surface[idx + 1 :])
    head = [e for e in surface if e.seq <= cut_seq]
    tail = [e for e in surface if e.seq > cut_seq]
    return head, tail


def retained_tail_projection_bytes(
    tail: Sequence[Event],
    *,
    turn: int,
    step: int,
    config: LoopConfig,
    fold_before_seq: int = 0,
    fold_keep_steps: int | None = None,
) -> int:
    turn_wm, step_wm = effective_fold_watermarks(tail, turn, step, config)
    total = 0
    for event in tail:
        if event.event_type not in (
            EventType.USER_MESSAGE,
            EventType.ASSISTANT_MESSAGE,
            EventType.TOOL_RESULT,
            EventType.RECONCILIATION_RESULT,
        ):
            continue
        message = message_from_data(event.payload["message"])
        if event.event_type == EventType.TOOL_RESULT:
            message = fold_tool_result_message(
                event,
                message,
                turn=turn,
                step=step,
                config=config,
                turn_watermark=turn_wm,
                step_watermark=step_wm,
                epoch_fold_before_seq=fold_before_seq,
                epoch_fold_keep_steps=fold_keep_steps,
            )
        total += _message_bytes(message)
    return total


def _fold_boundaries(
    tail: Sequence[Event], turn: int, recent_floor: int
) -> list[int]:
    boundaries: list[int] = []
    seen_steps: set[tuple[int, int]] = set()
    for event in tail:
        if event.event_type != EventType.TOOL_RESULT:
            continue
        if event.turn == turn and event.step >= recent_floor:
            continue
        if event.payload.get("origin_kind") == "approval":
            continue
        coord = (event.turn, event.step)
        if coord not in seen_steps:
            seen_steps.add(coord)
            boundaries.append(event.seq)
    return boundaries


def _fit_retained_tail(
    tail: Sequence[Event],
    *,
    turn: int,
    step: int,
    config: LoopConfig,
    budget: int,
) -> tuple[int, int | None] | None:
    keep_steps = max(1, config.compaction_keep_recent_steps)
    recent_floor = step - keep_steps + 1
    for boundary in _fold_boundaries(tail, turn, recent_floor):
        size = retained_tail_projection_bytes(
            tail,
            turn=turn,
            step=step,
            config=config,
            fold_before_seq=boundary,
            fold_keep_steps=keep_steps,
        )
        if size <= budget:
            return boundary, None
    end_seq = tail[-1].seq + 1
    for protected_steps in range(keep_steps, 0, -1):
        size = retained_tail_projection_bytes(
            tail,
            turn=turn,
            step=step,
            config=config,
            fold_before_seq=end_seq,
            fold_keep_steps=protected_steps,
        )
        if size <= budget:
            override = (
                None if protected_steps == keep_steps else protected_steps
            )
            return end_seq, override
    return None


def plan_partial_compaction(
    surface: Sequence[Event],
    cut_seq: int,
    *,
    turn: int,
    step: int,
    config: LoopConfig,
) -> tuple[int, int | None, int | None]:
    budget = config.compaction_max_retained_bytes
    if budget <= 0:
        return cut_seq, None, None
    events = [
        e for e in surface if is_surface_event(e.event_type, e.surface_op)
    ]
    _, tail = split_surface_at_cut(events, cut_seq)
    if not tail:
        return cut_seq, None, None
    raw_size = retained_tail_projection_bytes(
        tail, turn=turn, step=step, config=config
    )
    if raw_size <= budget:
        return cut_seq, None, None
    fitted = _fit_retained_tail(
        tail, turn=turn, step=step, config=config, budget=budget
    )
    if fitted is not None:
        return cut_seq, fitted[0], fitted[1]
    keep_turns = max(2, config.compaction_keep_recent_turns)
    keep_steps = max(1, config.compaction_keep_recent_steps)
    for later_keep in range(keep_turns - 1, -1, -1):
        for idx in _cut_candidates(events, turn, later_keep, keep_steps):
            if not _valid_cut(events, idx) or events[idx - 1].seq <= cut_seq:
                continue
            later_cut = events[idx - 1].seq
            later_tail = events[idx:]
            later_fit = _fit_retained_tail(
                later_tail, turn=turn, step=step, config=config, budget=budget
            )
            if later_fit is not None:
                return later_cut, later_fit[0], later_fit[1]
    return cut_seq, tail[-1].seq + 1, 1


def compaction_events(
    summary: str,
    surface_events: Sequence[Event],
    *,
    turn: int,
    step: int,
    retained_from_seq: int | None = None,
    ledger: str | None = None,
    fold_before_seq: int | None = None,
    fold_keep_steps: int | None = None,
    emergency_fold: bool = False,
) -> tuple[NewEvent, ...]:
    head_events = [
        e
        for e in surface_events
        if retained_from_seq is None or e.seq < retained_from_seq
    ]
    tail_events = [
        e
        for e in surface_events
        if retained_from_seq is not None
        and e.seq >= retained_from_seq
        and e.surface_op != SurfaceOp.EPOCH
    ]
    _require_paired_tool_intents(head_events)
    if retained_from_seq is not None:
        _require_paired_tool_intents(tail_events)
    sourced = head_events
    if retained_from_seq is not None:
        sourced = [e for e in head_events if e.surface_op != SurfaceOp.EPOCH]
    payload: dict[str, Any] = {
        "summary": summary.strip(),
        "source_seqs": (
            [[sourced[0].seq, sourced[-1].seq]] if sourced else []
        ),
    }
    if retained_from_seq is not None:
        payload["retained_from_seq"] = retained_from_seq
    if ledger is not None and ledger.strip():
        payload["ledger"] = ledger.strip()
    if fold_before_seq is not None and fold_before_seq > 0:
        payload["fold_before_seq"] = fold_before_seq
    if fold_keep_steps is not None and fold_keep_steps > 0:
        payload["fold_keep_steps"] = fold_keep_steps
    if emergency_fold:
        payload["emergency_fold"] = True
    events = [
        NewEvent(
            event_type=EventType.COMPACTION,
            turn=turn,
            step=step,
            surface_op=SurfaceOp.EPOCH,
            payload=payload,
        )
    ]
    working_context = latest_working_context(surface_events)
    if (
        retained_from_seq is not None
        and latest_working_context(tail_events) is not None
    ):
        working_context = None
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


def _keeps_current_turn_users(
    events: Sequence[Event], idx: int, current_turn: int
) -> bool:
    tail_ids = {e.event_id for e in events[idx:]}
    return all(
        e.event_id in tail_ids
        for e in events
        if e.event_type == EventType.USER_MESSAGE and e.turn == current_turn
    )


def _valid_emergency_cut(
    events: Sequence[Event], idx: int, current_turn: int
) -> bool:
    if not events or idx < 0 or idx >= len(events):
        return False
    if not _keeps_current_turn_users(events, idx, current_turn):
        return False
    head = events[:idx]
    if any(e.surface_op != SurfaceOp.EPOCH for e in head):
        return _paired_split(head, events[idx:])
    try:
        _require_paired_tool_intents(events)
    except InvariantViolation:
        return False
    return True


def _fallback_cut_index(
    events: Sequence[Event],
    current_turn: int,
    keep_recent_turns: int,
    keep_recent_steps: int,
) -> int | None:
    for keep_turns in (max(2, keep_recent_turns), 1, 0):
        for idx in _cut_candidates(
            events, current_turn, keep_turns, keep_recent_steps
        ):
            if _valid_emergency_cut(events, idx, current_turn):
                return idx
    steps = sorted(
        {
            e.step
            for e in events
            if e.surface_op != SurfaceOp.EPOCH
            and e.turn == current_turn
            and e.step >= 1
        },
        reverse=True,
    )
    for step in steps:
        step_idx = _boundary_index(events, current_turn, step)
        if step_idx is not None and _valid_emergency_cut(
            events, step_idx, current_turn
        ):
            return step_idx
    turns = sorted(
        {
            e.turn
            for e in events
            if e.surface_op != SurfaceOp.EPOCH and e.turn <= current_turn
        },
        reverse=True,
    )
    for boundary_turn in turns:
        turn_idx = _boundary_index(events, boundary_turn, 0)
        if turn_idx is not None and _valid_emergency_cut(
            events, turn_idx, current_turn
        ):
            return turn_idx
    return 0 if _valid_emergency_cut(events, 0, current_turn) else None


_FALLBACK_NOTE = (
    "[Deterministic fallback: earlier history truncated after compaction "
    "was unavailable; older tool outputs are folded as stubs recoverable "
    "via read_tool_result(event_id=...).]"
)


def deterministic_compaction_events(
    surface_events: Sequence[Event],
    *,
    turn: int,
    step: int,
    config: LoopConfig,
) -> tuple[NewEvent, ...]:
    events = [
        e
        for e in surface_events
        if is_surface_event(e.event_type, e.surface_op)
    ]
    prior_summary = next(
        (
            str(e.payload.get("summary", "")).strip()
            for e in reversed(events)
            if e.event_type == EventType.COMPACTION
        ),
        "",
    )
    prior_ledger = (
        latest_ledger(events) if config.compaction_ledger_enabled else None
    )
    idx = _fallback_cut_index(
        events,
        turn,
        max(2, config.compaction_keep_recent_turns),
        max(1, config.compaction_keep_recent_steps),
    )
    retained_from_seq = events[idx].seq if idx is not None else None
    fold_before_seq: int | None = None
    fold_keep_steps: int | None = None
    if events:
        fold_before_seq = events[-1].seq + 1
        fold_keep_steps = 1
    if prior_summary.endswith(_FALLBACK_NOTE):
        summary = prior_summary
    elif prior_summary:
        summary = f"{prior_summary}\n\n{_FALLBACK_NOTE}"
    else:
        summary = _FALLBACK_NOTE
    return compaction_events(
        summary,
        events,
        turn=turn,
        step=step,
        retained_from_seq=retained_from_seq,
        ledger=prior_ledger,
        fold_before_seq=fold_before_seq,
        fold_keep_steps=fold_keep_steps,
        emergency_fold=True,
    )
