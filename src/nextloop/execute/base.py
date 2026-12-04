from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ..contracts import (
    ToolCall,
    ToolOutcome,
    ToolRuntime,
    ToolSpec,
    ValidatedCall,
    ValidationIssue,
)


class ToolRuntimeWrapper:
    def __init__(self, runtime: ToolRuntime) -> None:
        self._runtime = runtime

    def catalog(self) -> Sequence[ToolSpec]:
        return self._runtime.catalog()

    def validate(
        self, calls: Sequence[ToolCall]
    ) -> tuple[tuple[ValidatedCall, ...], tuple[ValidationIssue, ...]]:
        return self._runtime.validate(calls)

    async def execute(
        self,
        call: ToolCall,
        arguments: Mapping[str, Any],
        *,
        session_id: str,
        turn: int,
        step: int,
        cancel: asyncio.Event,
    ) -> ToolOutcome:
        return await self._runtime.execute(
            call,
            arguments,
            session_id=session_id,
            turn=turn,
            step=step,
            cancel=cancel,
        )

    async def start(self) -> None:
        start = getattr(self._runtime, "start", None)
        if callable(start):
            await start()

    async def close(self) -> None:
        close = getattr(self._runtime, "close", None)
        if callable(close):
            await close()


class FilteredToolRuntime(ToolRuntimeWrapper):
    def __init__(
        self,
        runtime: ToolRuntime,
        allow: Callable[[ToolSpec], bool],
        *,
        reason: str = "Tool is blocked by the active policy",
    ) -> None:
        super().__init__(runtime)
        self._allow = allow
        self._reason = reason

    def catalog(self) -> Sequence[ToolSpec]:
        return tuple(
            spec for spec in self._runtime.catalog() if self._allow(spec)
        )

    def policy_issue(self, call: ToolCall) -> ValidationIssue | None:
        allowed = {spec.name for spec in self.catalog()}
        if call.name in allowed:
            return None
        return ValidationIssue(call.call_id, call.name, self._reason)

    def validate(
        self, calls: Sequence[ToolCall]
    ) -> tuple[tuple[ValidatedCall, ...], tuple[ValidationIssue, ...]]:
        allowed = {spec.name for spec in self.catalog()}
        visible = [call for call in calls if call.name in allowed]
        validated, issues = self._runtime.validate(visible)
        blocked = [
            ValidationIssue(
                call.call_id or f"unidentified_call_{index}",
                call.name,
                self._reason,
            )
            for index, call in enumerate(calls)
            if call.name not in allowed
        ]
        if blocked:
            return (), (*issues, *blocked)
        return validated, issues
