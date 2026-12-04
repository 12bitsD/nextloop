from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any

from ..contracts import (
    DEFAULT_TOOL_RESULT_BYTES,
    DEFAULT_TOOL_RESULT_FULL_MAX_BYTES,
    TOOL_RESULT_METADATA_BYTES,
    TOOL_RESULT_MIN_BYTES,
    Cancelled,
    Completed,
    EventType,
    Message,
    NewEvent,
    Skipped,
    SurfaceOp,
    ToolCall,
    ToolExecutionTiming,
    ToolOutcome,
    ToolResultMode,
    ToolSpec,
    UncertainHanging,
    UncertainSettled,
    new_id,
)
from .project import message_to_data


class BatchAction(StrEnum):
    NEXT_STEP = "next_step"
    FINALIZE = "finalize"
    CANCELLED = "cancelled"
    BLOCKED = "blocked"
    FAILED = "failed"


@dataclass(frozen=True)
class BatchDecision:
    action: BatchAction
    events: tuple[NewEvent, ...]
    final_content: str = ""
    error: str | None = None
    acquired_resources: frozenset[str] = frozenset()
    released_resources: frozenset[str] = frozenset()


def outcome_to_data(outcome: ToolOutcome) -> dict[str, Any]:
    if isinstance(outcome, Completed):
        return {
            "kind": "completed",
            "content": outcome.content,
            "is_error": outcome.is_error,
            "concludes_turn": outcome.concludes_turn,
            "structured": outcome.structured,
            "assets": list(outcome.assets),
            "release_resources": list(outcome.release_resources),
        }
    if isinstance(outcome, Skipped):
        return {"kind": "skipped", "reason": outcome.reason}
    if isinstance(outcome, Cancelled):
        return {
            "kind": "cancelled",
            "settled": outcome.settled,
            "partial_content": outcome.partial_content,
            "resource_locks": list(outcome.resource_locks),
        }
    if isinstance(outcome, UncertainSettled):
        return {
            "kind": "uncertain_settled",
            "content": outcome.content,
            "assets": list(outcome.assets),
        }
    if isinstance(outcome, UncertainHanging):
        return {
            "kind": "uncertain_hanging",
            "content": outcome.content,
            "resource_locks": list(outcome.resource_locks),
        }
    raise TypeError(f"Unsupported ToolOutcome: {type(outcome).__name__}")


def outcome_text(call: ToolCall, outcome: ToolOutcome) -> str:
    if isinstance(outcome, Completed):
        prefix = "[tool error]\n" if outcome.is_error else ""
        return prefix + outcome.content
    if isinstance(outcome, Skipped):
        return "[skipped]\n" + outcome.reason
    if isinstance(outcome, Cancelled):
        return (
            f"[cancelled settled={str(outcome.settled).lower()}]\n"
            + outcome.partial_content
        )
    if isinstance(outcome, UncertainSettled):
        return "[UNCERTAIN_EFFECT_SETTLED]\n" + outcome.content
    return "[UNCERTAIN_EFFECT_HANGING]\n" + outcome.content


def _char_width(lead: int) -> int:
    if lead < 0x80:
        return 1
    if lead < 0xE0:
        return 2
    if lead < 0xF0:
        return 3
    return 4


def _utf8_prefix(data: bytes, limit: int, *, offset: int = 0) -> bytes:
    if limit <= 0 or offset >= len(data):
        return b""
    start = offset
    while start < len(data) and (data[start] & 0xC0) == 0x80:
        start += 1
    if start >= len(data):
        return b""
    first_width = _char_width(data[start])
    if start + first_width > offset + limit:
        return data[start : start + first_width]
    end = min(len(data), offset + limit)
    if end < len(data):
        lead = end
        while lead > start and (data[lead] & 0xC0) == 0x80:
            lead -= 1
        if lead + _char_width(data[lead]) > end:
            end = lead
    return data[start:end]


def _utf8_suffix(data: bytes, limit: int) -> bytes:
    if limit <= 0 or not data:
        return b""
    start = max(0, len(data) - limit)
    while start < len(data) and (data[start] & 0xC0) == 0x80:
        start += 1
    return data[start:]


@dataclass(frozen=True)
class ResultPage:
    content: str
    total_bytes: int
    next_offset: int | None


def result_page_bytes(data: bytes, offset: int, limit: int) -> ResultPage:
    page = _utf8_prefix(data, limit, offset=offset)
    next_offset = offset + len(page)
    return ResultPage(
        content=page.decode("utf-8"),
        total_bytes=len(data),
        next_offset=next_offset if next_offset < len(data) else None,
    )


def result_page(content: str, offset: int, limit: int) -> ResultPage:
    return result_page_bytes(content.encode("utf-8"), offset, limit)


def project_result_content(
    content: str, mode: ToolResultMode, event_id: str, limit: int
) -> str:
    data = content.encode("utf-8")
    total = len(data)
    if total <= limit or mode == ToolResultMode.FULL:
        return content
    if limit < TOOL_RESULT_MIN_BYTES:
        raise ValueError("Tool Result budget is too small for preview metadata")
    body_budget = limit - TOOL_RESULT_METADATA_BYTES
    if mode == ToolResultMode.PAGED:
        page = result_page_bytes(data, 0, body_budget)
        return (
            f"[Tool result page: event_id={event_id} total_bytes={total} "
            f"next_offset={page.next_offset}]\n"
        ) + page.content
    head_budget = int(body_budget * 0.4)
    head = _utf8_prefix(data, head_budget)
    tail = _utf8_suffix(data, body_budget - head_budget)
    omitted = total - len(head) - len(tail)
    header = (
        f"[Tool result preview: event_id={event_id} total_bytes={total} "
        f"omitted_bytes={omitted}; use read_tool_result for missing content]\n"
    )
    return header + head.decode("utf-8") + "\n[...]\n" + tail.decode("utf-8")


def outcome_event(
    call: ToolCall,
    outcome: ToolOutcome,
    *,
    turn: int,
    step: int,
    suffix: str = "",
    timing: ToolExecutionTiming | None = None,
    # bits:allow(BCS004): established API/test-double signature
    recovered: bool = False,
    spec: ToolSpec | None = None,
    result_bytes: int = DEFAULT_TOOL_RESULT_BYTES,
) -> NewEvent:
    event_id = new_id("evt")
    if (
        isinstance(outcome, Completed)
        and not outcome.concludes_turn
        and spec is not None
        and spec.result_mode != ToolResultMode.FULL
    ):
        content = project_result_content(
            outcome.content, spec.result_mode, event_id, result_bytes
        )
        content = (
            ("[tool error]\n" if outcome.is_error else "") + content + suffix
        )
    else:
        content = outcome_text(call, outcome) + suffix
    message = Message(
        role="tool",
        content=content,
        tool_call_id=call.call_id,
        name=call.name,
    )
    payload: dict[str, Any] = {
        "call_id": call.call_id,
        "operation_id": call.operation_id,
        "message": message_to_data(message),
        "outcome": outcome_to_data(outcome),
    }
    if timing is not None:
        payload.update(
            started_at=timing.started_at,
            ended_at=timing.ended_at,
            duration_ms=timing.duration_ms,
        )
    elif isinstance(outcome, Skipped) and not recovered:
        payload.update(started_at=None, ended_at=None, duration_ms=0.0)
    if recovered:
        payload["recovered"] = True
    return NewEvent(
        event_type=EventType.TOOL_RESULT,
        turn=turn,
        step=step,
        surface_op=SurfaceOp.APPEND,
        payload=payload,
        event_id=event_id,
    )


def reconciliation_event(
    call: ToolCall,
    outcome: ToolOutcome,
    *,
    origin_turn: int,
    origin_step: int,
    turn: int,
    step: int,
    release_resources: tuple[str, ...] = (),
    timing: ToolExecutionTiming | None = None,
    # bits:allow(BCS004): established API/test-double signature
    recovered: bool = False,
    spec: ToolSpec | None = None,
    result_bytes: int = DEFAULT_TOOL_RESULT_BYTES,
) -> NewEvent:
    event = outcome_event(
        call,
        outcome,
        turn=turn,
        step=step,
        timing=timing,
        recovered=recovered,
        spec=spec,
        result_bytes=result_bytes,
    )
    payload = dict(event.payload)
    outcome_data = dict(payload["outcome"])
    if release_resources:
        outcome_data["release_resources"] = sorted(
            {*outcome_data.get("release_resources", ()), *release_resources}
        )
    message = dict(payload["message"])
    message.update(role="user", tool_call_id=None, name=None)
    message["content"] = (
        f"[Reconciliation Result operation_id={call.operation_id} "
        f"origin_turn={origin_turn} origin_step={origin_step}]\n"
        + str(message["content"])
    )
    payload.update(
        message=message,
        outcome=outcome_data,
        origin_turn=origin_turn,
        origin_step=origin_step,
    )
    return replace(
        event, event_type=EventType.RECONCILIATION_RESULT, payload=payload
    )


# bits:explain(BCS003): event projection; split risks parity; keep hot path
def settle_outcomes(
    outcomes: Sequence[tuple[ToolCall, ToolSpec, ToolOutcome]],
    *,
    turn: int,
    step: int,
    pacing_step_interval: int,
    blocked_resources: frozenset[str] = frozenset(),
    timings: Mapping[str, ToolExecutionTiming] | None = None,
    result_bytes: int = DEFAULT_TOOL_RESULT_BYTES,
    full_max_bytes: int = DEFAULT_TOOL_RESULT_FULL_MAX_BYTES,
) -> BatchDecision:
    events: list[NewEvent] = []
    acquired: set[str] = set()
    released: set[str] = set()
    final_content = ""
    cancelled = False
    overflow = False
    for index, (call, spec, outcome) in enumerate(outcomes):
        # bits:allow(BCS007): Python has no brace blocks
        suffix = ""
        if (
            index == len(outcomes) - 1
            and pacing_step_interval > 0
            and step % pacing_step_interval == 0
        ):
            suffix = (
                f"\n[Runtime: Step {step} reached; verify progress, converge, "
                "or ask the user if blocked]"
            )
        events.append(
            outcome_event(
                call,
                outcome,
                turn=turn,
                step=step,
                suffix=suffix,
                timing=(timings or {}).get(call.call_id),
                spec=spec,
                result_bytes=result_bytes,
            )
        )
        if isinstance(outcome, Completed):
            if (
                spec.result_mode == ToolResultMode.FULL
                or outcome.concludes_turn
            ) and len(outcome.content.encode("utf-8")) > full_max_bytes:
                overflow = True
            released.update(outcome.release_resources)
            for message in outcome.additional_messages:
                # bits:allow(BCS007): Python has no brace blocks
                marker = message.provider_data.get("working_context")
                payload: dict[str, Any] = {"message": message_to_data(message)}
                if isinstance(marker, Mapping):
                    payload["working_context"] = dict(marker)
                events.append(
                    NewEvent(
                        event_type=EventType.USER_MESSAGE,
                        turn=turn,
                        step=step,
                        surface_op=SurfaceOp.APPEND,
                        payload=payload,
                    )
                )
            if outcome.concludes_turn and not final_content:
                final_content = outcome.content
        elif isinstance(outcome, Cancelled):
            cancelled = True
            if not outcome.settled:
                acquired.update(outcome.resource_locks)
        elif isinstance(outcome, UncertainHanging):
            acquired.update(outcome.resource_locks)
    acquired.difference_update(released)
    has_hanging = any(
        isinstance(outcome, UncertainHanging) for _, _, outcome in outcomes
    )
    if blocked_resources or has_hanging:
        action = BatchAction.BLOCKED
    elif cancelled:
        action = BatchAction.CANCELLED
    elif overflow:
        action = BatchAction.FAILED
    elif final_content:
        action = BatchAction.FINALIZE
    else:
        action = BatchAction.NEXT_STEP
    error = None
    if action == BatchAction.BLOCKED:
        error = "Execution is blocked by unresolved resources: " + ", ".join(
            sorted(blocked_resources | acquired)
        )
    elif action == BatchAction.FAILED:
        error = "tool_result_full_limit"
    return BatchDecision(
        action=action,
        events=tuple(events),
        final_content=final_content,
        error=error,
        acquired_resources=frozenset(acquired),
        released_resources=frozenset(released),
    )
