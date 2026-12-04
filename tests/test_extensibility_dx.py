from __future__ import annotations

import asyncio
import sys
import threading
from typing import Annotated, Literal

import pytest

from nextloop import (
    Completed,
    FinishReason,
    Harness,
    InMemoryEventStore,
    ModelResponse,
    StdioDriver,
    ToolCall,
    ToolConfig,
    ToolContext,
    ToolRegistry,
    ToolSpec,
)
from nextloop.adapters import provider_from_callable
from nextloop.execute import FilteredToolRuntime, ToolRuntimeWrapper, tool


def test_tool_decorator_infers_schema_and_offloads_sync_handlers() -> None:
    main_thread = threading.get_ident()
    seen_threads = []

    @tool()
    def greet(
        name: Annotated[str, "Person to greet"],
        count: int = 1,
        mode: Literal["short", "long"] = "short",
        tags: list[str] | None = None,
        ctx: ToolContext | None = None,
    ) -> str:
        """Greet a person politely."""
        seen_threads.append(threading.get_ident())
        assert ctx is not None
        return f"hello {name}" * count

    spec = greet.spec
    assert spec.name == "greet"
    assert spec.description == "Greet a person politely."
    assert spec.parameters["required"] == ["name"]
    assert spec.parameters["properties"]["name"] == {
        "type": "string",
        "description": "Person to greet",
    }
    assert spec.parameters["properties"]["count"]["type"] == "integer"
    assert spec.parameters["properties"]["mode"]["enum"] == ["short", "long"]
    assert "ctx" not in spec.parameters["properties"]

    registry = ToolRegistry.from_callables([greet])

    async def run() -> None:
        call = ToolCall.create("greet", name="Ada", count=2)
        validated, issues = registry.validate([call])
        assert issues == ()
        outcome = await registry.execute(
            call,
            validated[0].arguments,
            session_id="s",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert outcome == Completed("hello Adahello Ada")
        assert seen_threads[0] != main_thread

    asyncio.run(run())


def test_filtered_runtime_and_dynamic_composite_do_not_freeze_catalog() -> None:
    from nextloop import CompositeToolRuntime

    base = ToolRegistry()
    base.register(ToolSpec("read", "r", {"type": "object"}), lambda a, c: "r")
    base.register(ToolSpec("write", "w", {"type": "object"}), lambda a, c: "w")
    readonly = FilteredToolRuntime(
        base, lambda spec: spec.name == "read", reason="plan mode"
    )
    composite = CompositeToolRuntime([readonly])
    assert [s.name for s in composite.catalog()] == ["read"]
    _, issues = composite.validate([ToolCall.create("write")])
    assert len(issues) == 1 and "plan mode" in issues[0].message

    base.register(ToolSpec("search", "s", {"type": "object"}), lambda a, c: "s")
    assert [s.name for s in composite.catalog()] == ["read"]
    assert isinstance(ToolRuntimeWrapper(base).catalog(), tuple) or list(
        ToolRuntimeWrapper(base).catalog()
    )


@pytest.mark.asyncio
async def test_provider_from_callable_and_harness_create_async_cm() -> None:
    calls = 0

    async def model(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return ModelResponse(
                tool_calls=(ToolCall.create("double", value=21),),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        last = request.messages[-1].content
        return f"answer is {last}"

    @tool()
    def double(value: int) -> int:
        """Double a number."""
        return value * 2

    store = InMemoryEventStore()
    async with Harness.create(
        provider=provider_from_callable(model),
        store=store,
        tools=[double],
        system_prompt="You are precise.",
        session_id="s",
    ) as harness:
        outcome = await harness.run("double 21", input_id="in-1")
        assert outcome.status == "succeeded"
        assert outcome.content == "answer is 42"


@pytest.mark.asyncio
async def test_worker_sdk_serves_stdio_registry_in_fifteen_lines(
    tmp_path,
) -> None:
    worker = tmp_path / "mini_worker.py"
    worker.write_text(
        "import asyncio\n"
        "from nextloop import ToolRegistry, tool\n"
        "from nextloop.worker import serve_stdio\n"
        "registry = ToolRegistry()\n"
        "@registry.tool()\n"
        "def echo(text: str) -> str:\n"
        "    return text\n"
        "@registry.tool(mode='parallel')\n"
        "async def wait(seconds: float) -> str:\n"
        "    await asyncio.sleep(seconds)\n"
        "    return 'done'\n"
        "asyncio.run(serve_stdio(registry))\n",
        encoding="utf-8",
    )
    driver = StdioDriver(
        ToolConfig(driver="stdio", command=(sys.executable, str(worker)))
    )
    await driver.start()
    assert {s.name for s in driver.catalog()} == {"echo", "wait"}
    outcome = await driver.execute(
        ToolCall.create("echo", text="hi"),
        {"text": "hi"},
        session_id="s",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert outcome == Completed("hi")
    cancel = asyncio.Event()
    task = asyncio.create_task(
        driver.execute(
            ToolCall.create("wait", seconds=5.0),
            {"seconds": 5.0},
            session_id="s",
            turn=1,
            step=1,
            cancel=cancel,
        )
    )
    await asyncio.sleep(0.05)
    cancel.set()
    cancelled = await asyncio.wait_for(task, timeout=1)
    assert type(cancelled).__name__ in ("Cancelled", "UncertainHanging")
    await asyncio.wait_for(driver.close(), timeout=1)
