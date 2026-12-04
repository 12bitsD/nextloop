from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
from helpers import FakeDelivery, FakeProvider, config, context, registry

from nextloop import (
    AgentLoop,
    AnthropicProvider,
    Completed,
    EventType,
    FinishReason,
    InMemoryEventStore,
    LoopConfig,
    ModelResponse,
    OpenAIProvider,
    ToolCall,
    ToolEffect,
    ToolExecutionMode,
    ToolRegistry,
    ToolSpec,
    TurnStatus,
    UncertainHanging,
    make_clear_working_context_message,
    make_working_context_message,
)
from nextloop.cli import main as cli_main


@pytest.mark.asyncio
async def test_heartbeat_loss_returns_clean_failure_without_stale_write() -> (
    None
):
    class LeaseDyingStore(InMemoryEventStore):
        def __init__(self):
            super().__init__(owner_id="a", lease_seconds=0.02)
            self.fail_renewals = False

        async def renew_writer(self, session_id, writer_epoch):
            if self.fail_renewals:
                raise RuntimeError("lease revoked")
            await super().renew_writer(session_id, writer_epoch)

    store = LeaseDyingStore()

    async def slow_model(request, *, attempt, cancel):
        store.fail_renewals = True
        await asyncio.sleep(0.05)
        return ModelResponse(content="late")

    outcome = await AgentLoop().run(
        context(store, FakeProvider([slow_model]), registry(), FakeDelivery())
    )
    assert outcome.status == TurnStatus.CANCELLED
    assert outcome.error == "writer_lease_lost"


@pytest.mark.asyncio
async def test_reconciliation_continue_turn_lets_model_finish_task() -> None:
    tools = ToolRegistry()
    attempts = 0

    def flaky(arguments, ctx):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return UncertainHanging("lost", resource_locks=("db",))
        return Completed("42")

    tools.register(
        ToolSpec(
            "compute",
            "c",
            {"type": "object"},
            effect=ToolEffect.IDEMPOTENT,
            resources=("db",),
        ),
        flaky,
    )
    store = InMemoryEventStore()
    loop = AgentLoop()
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=(ToolCall.create("compute"),),
                finish_reason=FinishReason.TOOL_CALLS,
            ),
            ModelResponse(content="reconciled: 42"),
        ]
    )
    await loop.run(context(store, provider, tools, FakeDelivery()))
    op_id = next(
        e.payload["operation_id"]
        for e in await store.load_recovery("s")
        if e.event_type == EventType.TOOL_CALL
    )
    outcome = await loop.retry_operation(
        context(store, provider, tools, FakeDelivery(), input_id="rec-1"),
        op_id,
        continue_turn=True,
    )
    assert outcome.status == TurnStatus.SUCCEEDED
    assert outcome.content == "reconciled: 42"
    assert outcome.final_message_id is not None
    assert any(
        "Reconciliation Result" in m.content
        for m in provider.requests[-1].messages
    )


@pytest.mark.asyncio
async def test_parallel_tools_use_rolling_pool_not_chunked_gather() -> None:
    tools = ToolRegistry()
    third_started = asyncio.Event()

    async def slow_first(arguments, ctx):
        await asyncio.wait_for(third_started.wait(), timeout=0.5)
        return Completed("first")

    async def quick_second(arguments, ctx):
        await asyncio.sleep(0.01)
        return Completed("second")

    async def third(arguments, ctx):
        third_started.set()
        return Completed("third")

    for name, handler in (
        ("t0", slow_first),
        ("t1", quick_second),
        ("t2", third),
    ):
        tools.register(
            ToolSpec(
                name, name, {"type": "object"}, mode=ToolExecutionMode.PARALLEL
            ),
            handler,
        )
    from nextloop.execute import BatchExecutor

    result = await BatchExecutor(tools, 2).execute(
        [ToolCall.create("t0"), ToolCall.create("t1"), ToolCall.create("t2")],
        session_id="s",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
        active_resources=frozenset(),
        commit=lambda events: asyncio.sleep(0),
        check_writer=lambda: asyncio.sleep(0),
    )
    assert [o.content for _, _, o in result.outcomes] == [
        "first",
        "second",
        "third",
    ]


@pytest.mark.asyncio
async def test_parallel_rolling_pool_dispatches_full_initial_window_on_stop() -> (
    None
):
    from nextloop import Skipped
    from nextloop.execute import BatchExecutor

    tools = ToolRegistry()
    invoked: list[str] = []

    def hang(arguments: dict, ctx: object) -> UncertainHanging:
        invoked.append("hang")
        return UncertainHanging("lost", resource_locks=("db",))

    def peer(arguments: dict, ctx: object) -> UncertainHanging:
        invoked.append("peer")
        return UncertainHanging("lost", resource_locks=("db",))

    def overflow(arguments: dict, ctx: object) -> Completed:
        invoked.append("overflow")
        return Completed("unreachable")

    for name, handler in (
        ("hang", hang),
        ("peer", peer),
        ("overflow", overflow),
    ):
        tools.register(
            ToolSpec(
                name, name, {"type": "object"}, mode=ToolExecutionMode.PARALLEL
            ),
            handler,
        )

    result = await BatchExecutor(tools, 2).execute(
        [
            ToolCall.create("hang"),
            ToolCall.create("peer"),
            ToolCall.create("overflow"),
        ],
        session_id="s",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
        active_resources=frozenset(),
        commit=lambda events: asyncio.sleep(0),
        check_writer=lambda: asyncio.sleep(0),
    )
    assert invoked == ["hang", "peer"]
    assert isinstance(result.outcomes[0][2], UncertainHanging)
    assert isinstance(result.outcomes[1][2], UncertainHanging)
    assert isinstance(result.outcomes[2][2], Skipped)


@pytest.mark.asyncio
async def test_parallel_rolling_pool_drains_siblings_when_one_task_raises() -> (
    None
):
    from nextloop import ToolRuntimeWrapper
    from nextloop.execute import BatchExecutor

    tools = ToolRegistry()
    peer_started = asyncio.Event()
    release_peer = asyncio.Event()
    peer_cancelled = False

    class BoomError(RuntimeError):
        pass

    async def peer(arguments: dict, ctx: object) -> Completed:
        nonlocal peer_cancelled
        peer_started.set()
        try:
            await release_peer.wait()
        except asyncio.CancelledError:
            peer_cancelled = True
            raise
        return Completed("unreachable")

    tools.register(
        ToolSpec(
            "boom", "boom", {"type": "object"}, mode=ToolExecutionMode.PARALLEL
        ),
        lambda arguments, ctx: Completed("unused"),
    )
    tools.register(
        ToolSpec(
            "peer", "peer", {"type": "object"}, mode=ToolExecutionMode.PARALLEL
        ),
        peer,
    )

    class CrashingRuntime(ToolRuntimeWrapper):
        async def execute(self, call, arguments, **kwargs):
            if call.name == "boom":
                await peer_started.wait()
                raise BoomError("crash")
            return await super().execute(call, arguments, **kwargs)

    executor = BatchExecutor(CrashingRuntime(tools), 2)
    with pytest.raises(BoomError):
        await executor.execute(
            [ToolCall.create("boom"), ToolCall.create("peer")],
            session_id="s",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
            active_resources=frozenset(),
            commit=lambda events: asyncio.sleep(0),
            check_writer=lambda: asyncio.sleep(0),
        )
    assert peer_cancelled


@pytest.mark.asyncio
async def test_default_compaction_prompt_compacts_out_of_the_box() -> None:
    assert LoopConfig(system_prompt="s").compaction_prompt.strip()
    outcome = await AgentLoop().run(
        context(
            InMemoryEventStore(),
            FakeProvider(
                [
                    ModelResponse(content="short summary"),
                    ModelResponse(content="done"),
                ]
            ),
            registry(),
            FakeDelivery(),
            initial_input="x" * 5000,
            config=config(
                compaction_prompt=LoopConfig(
                    system_prompt="s"
                ).compaction_prompt,
                context_window=1000,
                output_reserve=0,
            ),
        )
    )
    assert outcome.status == TurnStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_openai_stream_requests_usage_by_default() -> None:
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            content=(
                b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":3,"completion_tokens":1}}\n\n'
                b"data: [DONE]\n\n"
            ),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenAIProvider(
        model_id="m",
        base_url="https://api.example.test/v1",
        api_key="k",
        http_client=client,
    )
    from nextloop import CandidateRequest

    response = await provider.complete(
        CandidateRequest("s", 1, 1, (), ()), attempt=1, cancel=asyncio.Event()
    )
    assert bodies[0]["stream_options"] == {"include_usage": True}
    assert response.usage is not None and response.usage.input_tokens == 3
    await client.aclose()


@pytest.mark.asyncio
async def test_anthropic_cached_tokens_version_and_reasoning_preview() -> None:
    captured_headers = {}
    sse = (
        "event: message_start\n"
        'data: {"type":"message_start","message":{"usage":{"input_tokens":10,"cache_read_input_tokens":6,"cache_creation_input_tokens":2}}}\n\n'
        "event: content_block_start\n"
        'data: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}\n\n'
        "event: content_block_delta\n"
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"ponder"}}\n\n'
        "event: content_block_delta\n"
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"sig"}}\n\n'
        "event: message_delta\n"
        'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":4}}\n\n'
        "event: message_stop\n"
        'data: {"type":"message_stop"}\n\n'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(request.headers)
        return httpx.Response(200, content=sse.encode())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = AnthropicProvider(
        model_id="claude",
        base_url="https://api.example.test",
        api_key="k",
        http_client=client,
        anthropic_version="2026-10-21",
    )
    from nextloop import CandidateRequest

    deltas = []
    response = await provider.complete_with_preview(
        CandidateRequest("s", 1, 1, (), ()),
        attempt=1,
        cancel=asyncio.Event(),
        emit=deltas.append,
    )
    assert captured_headers["anthropic-version"] == "2026-10-21"
    assert (
        response.usage is not None and response.usage.cached_input_tokens == 8
    )
    assert {"channel": "reasoning", "delta": "ponder"} in deltas
    await client.aclose()


@pytest.mark.asyncio
async def test_retry_respects_retry_after_header() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                429, headers={"Retry-After": "0.08"}, content=b"slow down"
            )
        return httpx.Response(
            200,
            content=b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenAIProvider(
        model_id="m",
        base_url="https://api.example.test/v1",
        api_key="k",
        http_client=client,
    )

    store = InMemoryEventStore()
    started = time.monotonic()
    outcome = await AgentLoop().run(
        context(
            store,
            provider,
            registry(),
            FakeDelivery(),
            config=config(retry_backoff_seconds=0),
        )
    )
    assert outcome.status == TurnStatus.SUCCEEDED
    assert time.monotonic() - started >= 0.07
    await client.aclose()


def test_working_context_helpers_are_public() -> None:
    assert make_working_context_message("note").role == "user"
    assert make_clear_working_context_message().role == "user"


def test_cli_tools_list_and_smoke_show_full_results(
    tmp_path, capsys, monkeypatch
) -> None:
    from pathlib import Path

    from helpers import write_config

    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "examples"))
    skills_dir = tmp_path / "skills"
    skill = skills_dir / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: demo\ndescription: Demo skill\n---\nRead only body.\n"
    )
    path = write_config(
        tmp_path,
        '[[tools]]\ndriver = "python"\ntarget = "python_tools:register"\n'
        f'[skills]\npaths = ["{skills_dir}"]\n',
    )
    assert cli_main(["--json", "tools", "list", str(path)]) == 0
    listed = json.loads(capsys.readouterr().out)
    names = {item["name"] for item in listed}
    assert {"python_echo", "skill_view"} <= names
