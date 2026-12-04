from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field

from ..contracts import (
    ApprovalRequest,
    Cancelled,
    Completed,
    EventType,
    NewEvent,
    Skipped,
    ToolCall,
    ToolExecutionTiming,
    ToolOutcome,
    ToolRuntime,
    ToolSpec,
    UncertainHanging,
    UncertainSettled,
    ValidatedCall,
    ValidationIssue,
    utc_now,
)
from ..events.approval import approval_requested_event, make_approval_request
from .cleanup import wait_for_cleanup


@dataclass(frozen=True)
class BatchResult:
    outcomes: tuple[tuple[ToolCall, ToolSpec, ToolOutcome], ...] = ()
    issues: tuple[ValidationIssue, ...] = ()
    blocked_resources: frozenset[str] = frozenset()
    timings: Mapping[str, ToolExecutionTiming] = field(default_factory=dict)
    budget_reason: str | None = None
    approval: ApprovalRequest | None = None


class BatchExecutor:
    def __init__(
        self,
        registry: ToolRuntime,
        max_parallel: int,
        admit: Callable[[int], str | None] | None = None,
    ) -> None:
        self.registry = registry
        self.max_parallel = max_parallel
        self.admit = admit

    # bits:explain(BCS003): turn state machine; split risks order; preserve I/O
    async def execute(
        self,
        calls: Sequence[ToolCall],
        *,
        session_id: str,
        turn: int,
        step: int,
        cancel: asyncio.Event,
        active_resources: frozenset[str],
        commit: Callable[[Sequence[NewEvent]], Awaitable[None]],
        check_writer: Callable[[], Awaitable[None]],
        intent_events: Sequence[NewEvent] = (),
        # bits:allow(BCS004): established API/test-double signature
        approval_checked: bool = False,
    ) -> BatchResult:
        validated, issues = self.registry.validate(calls)
        if issues:
            return BatchResult(issues=issues)
        approval = (
            None
            if approval_checked
            else make_approval_request(validated, turn=turn, step=step)
        )
        if approval is not None:
            await commit([*intent_events, approval_requested_event(approval)])
            return BatchResult(approval=approval)
        blocked = frozenset(
            resource
            for item in validated
            for resource in item.spec.resources
            if resource in active_resources
        )
        if blocked:
            await commit(intent_events)
            return BatchResult(
                outcomes=tuple(
                    (
                        item.call,
                        item.spec,
                        Skipped(
                            "Blocked by unresolved resources: "
                            + ", ".join(sorted(blocked))
                        ),
                    )
                    for item in validated
                ),
                blocked_resources=blocked,
            )
        if self.admit is not None:
            reason = self.admit(len(validated))
            if reason is not None:
                await commit(intent_events)
                return BatchResult(budget_reason=reason)

        pending_intent = list(intent_events)

        async def commit_dispatch(event: NewEvent) -> None:
            nonlocal pending_intent
            batch, pending_intent = [*pending_intent, event], []
            await commit(batch)

        async def flush_intent() -> None:
            nonlocal pending_intent
            if pending_intent:
                batch, pending_intent = pending_intent, []
                await commit(batch)

        outcomes: list[tuple[ToolCall, ToolSpec, ToolOutcome]] = []
        timings: dict[str, ToolExecutionTiming] = {}
        index = 0
        truncated = False
        while index < len(validated):
            if cancel.is_set() or truncated:
                await flush_intent()
                outcomes.extend(
                    self._skip(
                        validated[index:],
                        "Cancelled or truncated before dispatch",
                    )
                )
                break
            current = validated[index]
            if current.spec.mode.value == "exclusive":
                outcome, timing = await self._run_one(
                    current,
                    session_id,
                    turn,
                    step,
                    cancel,
                    commit_dispatch,
                    check_writer,
                )
                outcomes.append((current.call, current.spec, outcome))
                timings[current.call.call_id] = timing
                index += 1
                if self._closes_batch(current.spec, outcome):
                    outcomes.extend(
                        self._skip(
                            validated[index:],
                            "Truncated after exclusive Tool outcome",
                        )
                    )
                    break
                continue

            group = []
            while (
                index < len(validated)
                and validated[index].spec.mode.value == "parallel"
            ):
                group.append(validated[index])
                index += 1
            if cancel.is_set() or truncated:
                await flush_intent()
                outcomes.extend(
                    self._skip(
                        group,
                        "Cancelled or truncated before parallel dispatch",
                    )
                )
                continue
            semaphore = asyncio.Semaphore(self.max_parallel)
            stop_group = asyncio.Event()

            async def run_rolling(
                item: ValidatedCall,
                *,
                preemptible: bool,
                semaphore: asyncio.Semaphore = semaphore,
                stop_group: asyncio.Event = stop_group,
            ) -> tuple[ToolOutcome, ToolExecutionTiming | None]:
                async with semaphore:
                    if preemptible and (cancel.is_set() or stop_group.is_set()):
                        return (
                            Skipped(
                                "Cancelled or truncated before parallel dispatch"
                            ),
                            None,
                        )
                    outcome, timing = await self._run_one(
                        item,
                        session_id,
                        turn,
                        step,
                        cancel,
                        commit_dispatch,
                        check_writer,
                    )
                    if self._requires_batch_stop(outcome):
                        stop_group.set()
                    return outcome, timing

            rolling = [
                asyncio.create_task(
                    run_rolling(item, preemptible=offset >= self.max_parallel)
                )
                for offset, item in enumerate(group)
            ]
            try:
                group_results = await asyncio.gather(*rolling)
            except BaseException:
                for task in rolling:
                    if not task.done():
                        task.cancel()

                async def drain(
                    tasks: Sequence[
                        asyncio.Task[
                            tuple[ToolOutcome, ToolExecutionTiming | None]
                        ]
                    ] = rolling,
                ) -> None:
                    await asyncio.gather(*tasks, return_exceptions=True)

                await wait_for_cleanup(asyncio.create_task(drain()))
                raise
            for item, (group_outcome, group_timing) in zip(
                group, group_results, strict=True
            ):
                outcomes.append((item.call, item.spec, group_outcome))
                if group_timing is not None:
                    timings[item.call.call_id] = group_timing
                if self._requires_batch_stop(group_outcome):
                    truncated = True
        await flush_intent()
        return BatchResult(outcomes=tuple(outcomes), timings=timings)

    async def _run_one(
        self,
        item: ValidatedCall,
        session_id: str,
        turn: int,
        step: int,
        cancel: asyncio.Event,
        commit: Callable[[NewEvent], Awaitable[None]],
        check_writer: Callable[[], Awaitable[None]],
    ) -> tuple[ToolOutcome, ToolExecutionTiming]:
        await commit(
            NewEvent(
                event_type=EventType.TOOL_CALL,
                turn=turn,
                step=step,
                payload={
                    "call_id": item.call.call_id,
                    "operation_id": item.call.operation_id,
                    "name": item.call.name,
                    "arguments": item.call.arguments,
                    "resources": list(item.spec.uncertain_resources),
                },
            )
        )
        await check_writer()
        started_at = utc_now()
        started = time.monotonic()
        outcome = await self.registry.execute(
            item.call,
            item.arguments,
            session_id=session_id,
            turn=turn,
            step=step,
            cancel=cancel,
        )
        return outcome, ToolExecutionTiming(
            started_at=started_at,
            ended_at=utc_now(),
            duration_ms=round((time.monotonic() - started) * 1000, 3),
        )

    @staticmethod
    def _skip(
        items: Sequence[ValidatedCall], reason: str
    ) -> list[tuple[ToolCall, ToolSpec, ToolOutcome]]:
        return [(item.call, item.spec, Skipped(reason)) for item in items]

    @staticmethod
    def _requires_batch_stop(outcome: ToolOutcome) -> bool:
        return isinstance(
            outcome, (Cancelled, UncertainSettled, UncertainHanging)
        ) or (isinstance(outcome, Completed) and outcome.concludes_turn)

    @classmethod
    def _closes_batch(cls, spec: ToolSpec, outcome: ToolOutcome) -> bool:
        return cls._requires_batch_stop(outcome) or (
            isinstance(outcome, Completed) and outcome.is_error
        )
