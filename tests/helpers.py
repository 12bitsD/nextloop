from __future__ import annotations

import inspect
import json
from pathlib import Path

from nextloop.adapters.memory import InMemoryEventStore
from nextloop.contracts import (
    ApprovalPolicy,
    CandidateRequest,
    Completed,
    EventType,
    LoopConfig,
    Message,
    NewEvent,
    ToolCall,
    ToolExecutionMode,
    ToolSpec,
    TurnContext,
)
from nextloop.execute.tools import ToolRegistry


class FakeProvider:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.attempts = []

    async def complete(self, request, *, attempt, cancel):
        self.requests.append(request)
        self.attempts.append((attempt, request.canonical_bytes()))
        if not self.responses:
            raise AssertionError("FakeProvider has no queued response")
        value = self.responses.pop(0)
        if callable(value):
            value = value(request=request, attempt=attempt, cancel=cancel)
            if inspect.isawaitable(value):
                value = await value
        if isinstance(value, BaseException):
            raise value
        return value


class FakeDelivery:
    def __init__(self, failures=0):
        self.failures = failures
        self.messages = []

    async def deliver(self, message):
        self.messages.append(message)
        if self.failures:
            self.failures -= 1
            raise RuntimeError("delivery receipt unavailable")


def config(**kwargs):
    kwargs.setdefault("system_prompt", "system")
    kwargs.setdefault("retry_backoff_seconds", 0)
    return LoopConfig(**kwargs)


class CountingEventStore(InMemoryEventStore):
    def __init__(self):
        super().__init__()
        self.recovery_reads = 0

    async def load_recovery(self, session_id):
        self.recovery_reads += 1
        return await super().load_recovery(session_id)


class MinimalEventStore(CountingEventStore):
    def __getattribute__(self, name):
        if name in ("get_event", "last_seq"):
            raise AttributeError(name)
        return super().__getattribute__(name)


READ = ToolSpec(
    "read",
    "Read one path",
    {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.PARALLEL,
)
WRITE = ToolSpec(
    "write", "Write one path", {"type": "object"}, resources=("workspace",)
)


def call(name="read", call_id="c1", path="a.txt"):
    return ToolCall(call_id, name, json.dumps({"path": path}))


def registry(read_handler=None, write_handler=None):
    tools = ToolRegistry()
    tools.register(
        READ, read_handler or (lambda arguments, context: "contents")
    )
    tools.register(
        WRITE,
        write_handler or (lambda arguments, context: Completed("written")),
    )
    return tools


def context(store, provider, tools, delivery, **kwargs):
    return TurnContext(
        session_id=kwargs.pop("session_id", "s"),
        initial_input=kwargs.pop("initial_input", "do the task"),
        config=kwargs.pop("config", config()),
        store=store,
        provider=provider,
        tools=tools,
        delivery=delivery,
        **kwargs,
    )


def approval_tools(invoked):
    tools = ToolRegistry()

    def write(arguments, ctx):
        invoked.append((arguments, ctx.operation_id))
        return Completed("written")

    tools.register(
        ToolSpec(
            "write",
            "Write after approval",
            {"type": "object"},
            approval=ApprovalPolicy("v1"),
        ),
        write,
    )
    return tools


def approval_events(events, event_type):
    return [event for event in events if event.event_type == event_type]


def closed_turn(turn=1):
    return [
        NewEvent(
            EventType.INPUT_ACCEPTED,
            turn=turn,
            step=0,
            payload={"input_id": f"in-{turn}", "content": "start"},
        ),
        NewEvent(EventType.TURN_START, turn=turn, step=0),
        NewEvent(
            EventType.TURN_END,
            turn=turn,
            step=1,
            payload={"status": "interrupted", "recovered": True},
        ),
    ]


def request(messages=None):
    return CandidateRequest(
        session_id="s",
        turn=1,
        step=1,
        messages=messages
        or (
            Message(role="system", content="system"),
            Message(role="user", content="hello"),
        ),
        tools=(
            ToolSpec(
                "read",
                "Read a file",
                {"type": "object", "properties": {"path": {"type": "string"}}},
            ),
        ),
    )


def openai_chunk(delta, finish_reason=None):
    return {"choices": [{"delta": delta, "finish_reason": finish_reason}]}


BASE = """
schema = "nextloop.harness/v1"
min_nextloop = "0.3.0rc1"
[provider]
protocol = "openai"
model_id = "test-model"
base_url = "https://example.invalid/v1"
api_key_env = "NEXTLOOP_TEST_KEY"
"""


def write_config(tmp_path: Path, extra: str = "") -> Path:
    path = tmp_path / "harness.toml"
    path.write_text(BASE + extra, encoding="utf-8")
    return path
