from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from nextloop import (
    AgentLoop,
    ApprovalPolicy,
    EventType,
    FinishReason,
    InMemoryEventStore,
    LoopConfig,
    MemoryDeliveryOwner,
    ModelResponse,
    ToolCall,
    ToolEffect,
    ToolExecutionMode,
    ToolOutcome,
    ToolRegistry,
    ToolRuntime,
    ToolSpec,
    TurnContext,
    ValidatedCall,
    ValidationIssue,
)

PLAN_TEXT = "1. Review goal\n2. Write greeting to notes.txt"
NOTES_TEXT = "hello from approved plan"
PLAN_MODE_TOOLS = frozenset({"read_file", "write_plan", "exit_plan_mode"})


@dataclass
class PlanGate:
    mode: str = "plan"


class PlanModeRuntime:
    def __init__(self, inner: ToolRuntime, gate: PlanGate) -> None:
        self.inner = inner
        self.gate = gate

    def catalog(self) -> Sequence[ToolSpec]:
        specs = self.inner.catalog()
        if self.gate.mode == "execute":
            return specs
        return tuple(spec for spec in specs if spec.name in PLAN_MODE_TOOLS)

    def validate(
        self, calls: Sequence[ToolCall]
    ) -> tuple[tuple[ValidatedCall, ...], tuple[ValidationIssue, ...]]:
        validated, issues = self.inner.validate(calls)
        if self.gate.mode == "execute":
            return validated, issues
        blocked = tuple(
            ValidationIssue(
                item.call.call_id,
                item.call.name,
                f"Blocked by plan mode: '{item.call.name}' requires an "
                "approved plan (call exit_plan_mode first)",
            )
            for item in validated
            if item.call.name not in PLAN_MODE_TOOLS
        )
        return validated, (*issues, *blocked)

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
        return await self.inner.execute(
            call,
            arguments,
            session_id=session_id,
            turn=turn,
            step=step,
            cancel=cancel,
        )


def make_tools(workspace: dict[str, str], gate: PlanGate) -> ToolRegistry:
    tools = ToolRegistry()

    def read_file(arguments: Mapping[str, Any], context: Any) -> str:
        path = str(arguments["path"])
        return workspace.get(path, f"File not found: {path}")

    def write_plan(arguments: Mapping[str, Any], context: Any) -> str:
        workspace["PLAN.md"] = str(arguments["content"])
        return "Plan saved to PLAN.md"

    def write_file(arguments: Mapping[str, Any], context: Any) -> str:
        path = str(arguments["path"])
        workspace[path] = str(arguments["content"])
        return f"Wrote {path}"

    def exit_plan_mode(arguments: Mapping[str, Any], context: Any) -> str:
        gate.mode = "execute"
        return "Plan approved. Write tools are now enabled."

    tools.register(
        ToolSpec(
            "read_file",
            "Read a file from the workspace",
            {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
            mode=ToolExecutionMode.PARALLEL,
            effect=ToolEffect.READ_ONLY,
        ),
        read_file,
    )
    tools.register(
        ToolSpec(
            "write_plan",
            "Save the proposed plan to PLAN.md (allowed in plan mode)",
            {
                "type": "object",
                "properties": {"content": {"type": "string"}},
                "required": ["content"],
                "additionalProperties": False,
            },
            effect=ToolEffect.READ_ONLY,
        ),
        write_plan,
    )
    tools.register(
        ToolSpec(
            "write_file",
            "Write a workspace file (blocked until the plan is approved)",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.NON_IDEMPOTENT,
        ),
        write_file,
    )
    tools.register(
        ToolSpec(
            "exit_plan_mode",
            "Ask the human to approve the plan and enable write tools",
            {
                "type": "object",
                "properties": {"plan": {"type": "string"}},
                "required": ["plan"],
                "additionalProperties": False,
            },
            effect=ToolEffect.READ_ONLY,
            approval=ApprovalPolicy(version="plan-gate-v1"),
        ),
        exit_plan_mode,
    )
    return tools


class ScriptedProvider:
    def __init__(self) -> None:
        self.catalogs: dict[tuple[int, int], list[str]] = {}

    async def complete(
        self, request: Any, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        names = [spec.name for spec in request.tools]
        self.catalogs[(request.turn, request.step)] = names
        if request.turn == 1:
            if request.step == 1:
                return ModelResponse(
                    tool_calls=(
                        ToolCall(
                            "sneak-1",
                            "write_file",
                            '{"path":"notes.txt","content":"sneaky"}',
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            if request.step == 2:
                return ModelResponse(
                    tool_calls=(
                        ToolCall(
                            "plan-1",
                            "write_plan",
                            json.dumps({"content": PLAN_TEXT}),
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "exit-1",
                        "exit_plan_mode",
                        json.dumps({"plan": PLAN_TEXT}),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if request.step == 2:
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "write-2",
                        "write_file",
                        json.dumps(
                            {"path": "notes.txt", "content": NOTES_TEXT}
                        ),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if "write_file" in names:
            return ModelResponse(content="Wrote notes.txt after plan approval.")
        return ModelResponse(
            content="Still in plan mode; notes.txt was not written."
        )


async def run_demo(*, approve: bool = True) -> dict[str, Any]:
    session_id = "plan-mode-demo"
    workspace: dict[str, str] = {}
    gate = PlanGate()
    policy = PlanModeRuntime(make_tools(workspace, gate), gate)
    store = InMemoryEventStore()
    provider = ScriptedProvider()
    delivery = MemoryDeliveryOwner()
    loop = AgentLoop()
    config = LoopConfig(
        system_prompt=(
            "Explore read-only first. Save your plan with write_plan, then "
            "call exit_plan_mode. Only modify files after approval."
        )
    )

    turn1 = await loop.run(
        TurnContext(
            session_id=session_id,
            initial_input="Write a greeting to notes.txt",
            config=config,
            store=store,
            provider=provider,
            tools=policy,
            delivery=delivery,
            input_id="plan-turn-1",
        )
    )
    notes_after_turn1 = workspace.get("notes.txt")

    events = await store.load_recovery(session_id)
    request_event = next(
        event
        for event in reversed(events)
        if event.event_type == EventType.APPROVAL_REQUESTED
    )
    decisions = {
        str(item["operation_id"]): approve
        for item in request_event.payload["items"]
    }
    resume_input = (
        "Plan approved; write notes.txt."
        if approve
        else "Plan rejected. Stay in plan mode and revise."
    )
    turn2 = await loop.resume(
        TurnContext(
            session_id=session_id,
            initial_input=resume_input,
            config=config,
            store=store,
            provider=provider,
            tools=policy,
            delivery=delivery,
            input_id="plan-turn-2",
        ),
        decisions=decisions,
        reject_all=not approve,
        new_input=resume_input,
    )

    history = await store.load_recovery(session_id)
    dispatched = [
        (event.turn, str(event.payload["name"]))
        for event in history
        if event.event_type == EventType.TOOL_CALL
    ]
    return {
        "turn1_status": turn1.status.value,
        "turn2_status": turn2.status.value,
        "mode": gate.mode,
        "notes_after_turn1": notes_after_turn1,
        "rejected_batches": sum(
            1
            for event in history
            if event.event_type == EventType.TOOL_BATCH_REJECTED
        ),
        "turn1_dispatched_tools": [
            name for turn, name in dispatched if turn == 1
        ],
        "turn2_dispatched_tools": [
            name for turn, name in dispatched if turn == 2
        ],
        "turn1_step1_tools": provider.catalogs[(1, 1)],
        "turn2_step2_tools": provider.catalogs[(2, 2)],
        "workspace": dict(workspace),
        "final_message": delivery.messages[-1].content,
    }


async def main() -> None:
    result = await run_demo(approve=True)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
