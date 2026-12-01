from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from nextloop import (
    AgentLoop,
    Completed,
    FinishReason,
    InMemoryEventStore,
    LoopConfig,
    MemoryDeliveryOwner,
    ModelResponse,
    ModelUsage,
    ToolCall,
    ToolEffect,
    ToolExecutionMode,
    ToolRegistry,
    ToolSpec,
    TurnContext,
    TurnStatus,
    TurnTrace,
    project_traces,
)


@dataclass
class GoalState:
    objective: str
    status: str = "active"
    summary: str = ""


@dataclass(frozen=True)
class GoalResult:
    status: str
    turns_run: int
    summary: str
    total_input_tokens: int
    total_output_tokens: int
    total_tokens: int
    final_message: str


class GoalRunner:
    def __init__(
        self,
        base: TurnContext,
        state: GoalState,
        delivery: MemoryDeliveryOwner,
        *,
        max_turns: int = 3,
        max_total_tokens: int | None = None,
    ) -> None:
        self.base = base
        self.state = state
        self.delivery = delivery
        self.max_turns = max_turns
        self.max_total_tokens = max_total_tokens

    async def run(self, loop: AgentLoop) -> GoalResult:
        for index in range(1, self.max_turns + 1):
            prompt = (
                self.state.objective
                if index == 1
                else (
                    f"The goal is still active: {self.state.objective}\n"
                    "Continue from the session history. Call report_goal "
                    "once the goal is completed or blocked."
                )
            )
            outcome = await loop.run(
                replace(
                    self.base,
                    initial_input=prompt,
                    input_id=f"goal-turn-{index}",
                )
            )
            input_tokens, output_tokens = await self._usage()
            if self.state.status != "active":
                return self._result(index, input_tokens, output_tokens)
            if outcome.status != TurnStatus.SUCCEEDED:
                self.state.status = "failed"
                self.state.summary = (
                    f"Turn ended as {outcome.status.value}: "
                    f"{outcome.error or 'no error detail'}"
                )
                return self._result(index, input_tokens, output_tokens)
            if (
                self.max_total_tokens is not None
                and input_tokens + output_tokens >= self.max_total_tokens
            ):
                self.state.status = "budget_exhausted"
                return self._result(index, input_tokens, output_tokens)
        self.state.status = "budget_exhausted"
        input_tokens, output_tokens = await self._usage()
        return self._result(self.max_turns, input_tokens, output_tokens)

    async def _usage(self) -> tuple[int, int]:
        events = await self.base.store.load_recovery(self.base.session_id)
        turns = [
            record
            for record in project_traces(events)
            if isinstance(record, TurnTrace)
        ]
        input_tokens = sum(
            record.usage.input_tokens or 0
            for record in turns
            if record.usage is not None
        )
        output_tokens = sum(
            record.usage.output_tokens or 0
            for record in turns
            if record.usage is not None
        )
        return input_tokens, output_tokens

    def _result(
        self, turns_run: int, input_tokens: int, output_tokens: int
    ) -> GoalResult:
        return GoalResult(
            status=self.state.status,
            turns_run=turns_run,
            summary=self.state.summary,
            total_input_tokens=input_tokens,
            total_output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            final_message=(
                self.delivery.messages[-1].content
                if self.delivery.messages
                else ""
            ),
        )


def make_tools(drafts: dict[str, str], state: GoalState) -> ToolRegistry:
    tools = ToolRegistry()

    def save_draft(arguments: Mapping[str, Any], context: Any) -> str:
        drafts["draft"] = str(arguments["text"])
        return "Draft saved"

    def read_draft(arguments: Mapping[str, Any], context: Any) -> str:
        return drafts.get("draft", "No draft saved")

    def report_goal(arguments: Mapping[str, Any], context: Any) -> Completed:
        state.status = str(arguments["status"])
        state.summary = str(arguments["summary"])
        return Completed(state.summary, concludes_turn=True)

    tools.register(
        ToolSpec(
            "save_draft",
            "Save a draft text",
            {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
                "additionalProperties": False,
            },
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.IDEMPOTENT,
        ),
        save_draft,
    )
    tools.register(
        ToolSpec(
            "read_draft",
            "Read the saved draft",
            {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            mode=ToolExecutionMode.PARALLEL,
            effect=ToolEffect.READ_ONLY,
        ),
        read_draft,
    )
    tools.register(
        ToolSpec(
            "report_goal",
            "Report that the goal is completed or blocked, with evidence",
            {
                "type": "object",
                "properties": {
                    "status": {"enum": ["completed", "blocked"]},
                    "summary": {"type": "string"},
                },
                "required": ["status", "summary"],
                "additionalProperties": False,
            },
            effect=ToolEffect.READ_ONLY,
        ),
        report_goal,
    )
    return tools


class ScriptedProvider:
    async def complete(
        self, request: Any, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        if request.turn == 1:
            if request.step == 1:
                return ModelResponse(
                    tool_calls=(
                        ToolCall(
                            "save-1", "save_draft", '{"text":"hello goal"}'
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                    usage=ModelUsage(input_tokens=10, output_tokens=5),
                )
            return ModelResponse(content="Draft saved.")
        if request.step == 1:
            return ModelResponse(
                tool_calls=(ToolCall("read-1", "read_draft", "{}"),),
                finish_reason=FinishReason.TOOL_CALLS,
                usage=ModelUsage(input_tokens=20, output_tokens=8),
            )
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    "report-1",
                    "report_goal",
                    json.dumps(
                        {
                            "status": "completed",
                            "summary": "Draft saved and verified.",
                        }
                    ),
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


async def run_demo(
    *, max_turns: int = 3, max_total_tokens: int | None = None
) -> dict[str, Any]:
    state = GoalState(objective="Save a draft greeting and verify it.")
    drafts: dict[str, str] = {}
    delivery = MemoryDeliveryOwner()
    base = TurnContext(
        session_id="goal-loop-demo",
        initial_input=state.objective,
        config=LoopConfig(
            system_prompt=(
                "Work toward the user's goal. Verify your work with tools, "
                "then call report_goal with status and summary."
            )
        ),
        store=InMemoryEventStore(),
        provider=ScriptedProvider(),
        tools=make_tools(drafts, state),
        delivery=delivery,
    )
    runner = GoalRunner(
        base,
        state,
        delivery,
        max_turns=max_turns,
        max_total_tokens=max_total_tokens,
    )
    result = await runner.run(AgentLoop())
    return dataclasses.asdict(result)


async def main() -> None:
    result = await run_demo(max_turns=3)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
