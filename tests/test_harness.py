from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from helpers import (
    BASE,
    FakeDelivery,
    FakeProvider,
    call,
    context,
    write_config,
)

from nextloop import (
    AgentLoop,
    ApprovalPolicy,
    Completed,
    CompositeToolRuntime,
    EventType,
    FinishReason,
    Harness,
    HarnessError,
    InMemoryEventStore,
    LoopConfig,
    ModelResponse,
    NewEvent,
    SessionDeletedError,
    SQLiteEventStore,
    SteerStatus,
    ToolCall,
    ToolEffect,
    ToolRegistry,
    ToolSpec,
    TurnStatus,
    UncertainHanging,
    load_harness_spec,
    with_result_reads,
)
from nextloop.events.project import (
    make_clear_working_context_message,
    make_working_context_message,
)


def test_load_valid_config_without_credentials(tmp_path: Path) -> None:
    spec = load_harness_spec(write_config(tmp_path))
    assert spec.provider.model_id == "test-model"
    assert spec.store.driver == "memory"


def test_store_lease_and_pending_limit_config(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        '[store]\nowner_id = "owner-a"\nlease_seconds = 0.25\n[loop]\nmax_pending_inputs = 0\n',
    )

    harness = Harness.load(path)

    assert harness.spec.store.owner_id == "owner-a"
    assert harness.store.lease_seconds == 0.25
    assert harness.spec.loop.max_pending_inputs == 0


@pytest.mark.parametrize(
    ("fragment", "message"),
    [
        ('api_key = "literal"', "plaintext credentials"),
        ("unknown = true", "unknown field"),
        ('min_nextloop = "99.0.0"', "requires nextloop"),
        ('min_nextloop = "0.3"', "full x.y.z"),
        (
            '[provider.default_parameters]\nACCESS_TOKEN = "literal"',
            "plaintext credentials",
        ),
        (
            '[provider.default_parameters.headers]\nAuthorization = "literal"',
            "plaintext credentials",
        ),
        (
            '[provider.default_parameters]\nclient_secret = "literal"',
            "plaintext credentials",
        ),
    ],
)
def test_invalid_config_fails_before_execution(
    tmp_path: Path, fragment: str, message: str
) -> None:
    path = tmp_path / "harness.toml"
    if fragment.startswith("min_nextloop"):
        text = BASE.replace('min_nextloop = "0.3.0rc1"', fragment)
    else:
        text = BASE + fragment
    path.write_text(text, encoding="utf-8")
    with pytest.raises(HarnessError, match=message):
        load_harness_spec(path)


def test_missing_tool_target_and_invalid_skill_path(tmp_path: Path) -> None:
    with pytest.raises(HarnessError, match="target"):
        load_harness_spec(
            write_config(tmp_path, '[[tools]]\ndriver = "python"\n')
        )
    with pytest.raises(HarnessError, match="does not exist"):
        load_harness_spec(
            write_config(tmp_path, '[skills]\npaths = ["missing"]\n')
        )


def test_python_registration_and_batch_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = tmp_path / "registered_tools.py"
    module.write_text(
        "from nextloop import ToolSpec\n"
        "calls = []\n"
        "def register(registry):\n"
        "    registry.register(ToolSpec('add', 'Add', {'type': 'object', "
        "'properties': {'value': {'type': 'integer'}}, 'required': ['value']}), "
        "lambda arguments, context: calls.append(arguments) or arguments['value'] + 1)\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    runtime = CompositeToolRuntime.from_configs(
        [
            load_harness_spec(
                write_config(
                    tmp_path,
                    '[[tools]]\ndriver = "python"\ntarget = "registered_tools:register"\n',
                )
            ).tools[0]
        ]
    )
    call = ToolCall("1", "add", '{"value": 2}')
    outcome = asyncio.run(
        runtime.execute(
            call,
            {"value": 2},
            session_id="s",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
    )
    assert isinstance(outcome, Completed) and outcome.structured == 3
    _, issues = runtime.validate([ToolCall("2", "add", '{"value": "bad"}')])
    assert issues and issues[0].message.startswith("$.value")


def test_duplicate_tools_fail() -> None:
    first = ToolRegistry()
    second = ToolRegistry()
    spec = ToolSpec("same", "same", {"type": "object"})
    first.register(spec, lambda arguments, context: None)
    second.register(spec, lambda arguments, context: None)
    with pytest.raises(HarnessError, match="Duplicate Tool"):
        CompositeToolRuntime([first, second])


async def test_harness_skill_dependencies(tmp_path: Path) -> None:
    skill = tmp_path / "skill" / "SKILL.md"
    skill.parent.mkdir()
    skill.write_text(
        "---\nname: needs-tool\ndescription: test\nrequires_tools: [absent]\n---\nBody\n",
        encoding="utf-8",
    )
    harness = Harness.load(
        write_config(tmp_path, '[skills]\npaths = ["skill"]\n')
    )
    with pytest.raises(Exception, match="missing required Tool"):
        await harness.check()
    await harness.close()


async def test_harness_runs_tool_and_skill_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from helpers import FakeProvider

    from nextloop import FinishReason, ModelResponse, TurnStatus

    module = tmp_path / "turn_tools.py"
    module.write_text(
        "from nextloop import ToolSpec\n"
        "def register(registry):\n"
        "    registry.register(ToolSpec('echo', 'Echo', {'type': 'object'}), "
        "lambda arguments, context: arguments['text'])\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    skill = tmp_path / "skill" / "SKILL.md"
    skill.parent.mkdir()
    skill.write_text(
        "---\nname: guide\ndescription: Guide\nrequires_tools: [echo]\n---\nUse echo.\n",
        encoding="utf-8",
    )
    config = write_config(
        tmp_path,
        '[[tools]]\ndriver = "python"\ntarget = "turn_tools:register"\n'
        '[skills]\npaths = ["skill"]\n',
    )
    harness = Harness.load(config)
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=(ToolCall("1", "echo", '{"text":"hello"}'),),
                finish_reason=FinishReason.TOOL_CALLS,
            ),
            ModelResponse(content="done"),
        ]
    )
    monkeypatch.setenv("NEXTLOOP_TEST_KEY", "not-used")
    monkeypatch.setattr(harness, "_make_provider", lambda: provider)
    outcome = await harness.run("start")
    assert outcome.status == TurnStatus.SUCCEEDED
    assert harness.delivery.messages[0].content == "done"
    assert "guide: Guide" in provider.requests[0].messages[0].content
    assert provider.requests[1].messages[-1].content == "hello"
    await harness.close()


def test_invalid_python_tool_schema_has_target_and_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "bad_schema.py").write_text(
        "from nextloop import ToolSpec\n"
        "def register(registry):\n"
        "    registry.register(ToolSpec('broken', 'Broken', {'type': 'not-a-type'}), "
        "lambda arguments, context: None)\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    config = write_config(
        tmp_path,
        '[[tools]]\ndriver = "python"\ntarget = "bad_schema:register"\n',
    )
    with pytest.raises(
        HarnessError, match="bad_schema:register.*broken.*invalid JSON Schema"
    ):
        Harness.load(config)


async def test_invalid_stdio_tool_schema_has_worker_and_name(
    tmp_path: Path,
) -> None:
    worker = tmp_path / "bad_worker.py"
    worker.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    request = json.loads(line)\n"
        "    result = {'protocolVersion': 'nextloop.stdio/v1'} "
        "if request['method'] == 'initialize' else {'tools': [{'name': 'broken', "
        "'parameters': {'type': 'not-a-type'}}]}\n"
        "    response = {'jsonrpc': '2.0', 'id': request['id'], 'result': result}\n"
        "    print(json.dumps(response), flush=True)\n",
        encoding="utf-8",
    )
    config = write_config(
        tmp_path,
        f'[[tools]]\ndriver = "stdio"\ncommand = ["{sys.executable}", "{worker}"]\n',
    )
    harness = Harness.load(config)
    with pytest.raises(HarnessError, match="stdio worker.*broken"):
        await harness.check()
    await harness.close()


@pytest.mark.parametrize("name", ["bad.name", "bad name", "1tool", "a" * 65])
def test_composite_rejects_provider_incompatible_tool_names(name: str) -> None:
    registry = ToolRegistry()
    registry.register(
        ToolSpec(name, "Invalid", {"type": "object"}),
        lambda arguments, context: None,
    )
    with pytest.raises(HarnessError, match="invalid name"):
        CompositeToolRuntime([registry])


def test_composite_accepts_namespaced_and_64_character_names() -> None:
    registry = ToolRegistry()
    for name in ("worker__echo", "a" * 64):
        # bits:allow(BCS007): Python has no brace blocks
        registry.register(
            ToolSpec(name, "Valid", {"type": "object"}),
            lambda arguments, context: None,
        )
    runtime = CompositeToolRuntime([registry])
    assert {spec.name for spec in runtime.catalog()} == {
        "worker__echo",
        "a" * 64,
    }


async def test_all_runtime_validation_entry_points_match() -> None:
    from nextloop import StdioDriver, ToolConfig

    registry = ToolRegistry()
    spec = ToolSpec(
        "consistent",
        "Consistent",
        {
            "type": "object",
            "properties": {"value": {"type": "integer"}},
            "required": ["value"],
        },
    )
    registry.register(spec, lambda arguments, context: None)
    composite = CompositeToolRuntime([registry])
    stdio = StdioDriver(
        ToolConfig(driver="stdio", command=(sys.executable, "-c", ""))
    )
    stdio._specs = (spec,)
    calls = [
        ToolCall("1", "consistent", '{"value":"bad"}'),
        ToolCall("2", "missing", "{}"),
    ]
    expected = [issue.to_dict() for issue in registry.validate(calls)[1]]
    assert [
        issue.to_dict() for issue in composite.validate(calls)[1]
    ] == expected
    assert [issue.to_dict() for issue in stdio.validate(calls)[1]] == expected


@pytest.mark.parametrize(
    "fragment",
    [
        '[provider.default_parameters]\nmodel = "other"',
        "[loop.compaction_parameters]\nstream = false",
    ],
)
def test_reserved_model_parameters_fail_at_load(
    tmp_path: Path, fragment: str
) -> None:
    with pytest.raises(HarnessError, match="reserved"):
        load_harness_spec(write_config(tmp_path, fragment))


def test_load_loop_model_parameters_without_local_value_validation(
    tmp_path: Path,
) -> None:
    spec = load_harness_spec(
        write_config(
            tmp_path,
            "[loop.parameters]\ntemperature = -0.5\ntop_k = 0\n"
            "[loop.compaction_parameters]\ntemperature = 0\n",
        )
    )
    assert spec.loop.parameters == {"temperature": -0.5, "top_k": 0}
    assert spec.loop.compaction_parameters == {"temperature": 0}


class TrackingStore(InMemoryEventStore):
    def __init__(self):
        super().__init__()
        self.closed = False

    def close(self):
        self.closed = True


class TrackingTools(ToolRegistry):
    def __init__(self):
        super().__init__()
        self.closed = False

    async def close(self):
        self.closed = True


async def test_harness_injects_adapters_without_closing_caller_dependencies(
    tmp_path,
):
    store = TrackingStore()
    tools = TrackingTools()
    tools.register(
        ToolSpec("echo", "Echo", {"type": "object"}),
        lambda arguments, context: arguments["text"],
    )
    delivery = FakeDelivery()
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=(ToolCall("c1", "echo", '{"text":"hello"}'),),
                finish_reason=FinishReason.TOOL_CALLS,
            ),
            ModelResponse(content="done"),
        ]
    )
    traces = []
    harness = Harness.load(
        write_config(tmp_path),
        session_id="injected",
        provider=provider,
        store=store,
        delivery=delivery,
        tools=tools,
        exporter=traces.append,
    )

    outcome = await harness.run("start")
    history = await harness.history()
    await harness.close()

    assert outcome.status == TurnStatus.SUCCEEDED
    assert delivery.messages[0].content == "done"
    assert len(history) == 4
    assert traces
    assert not store.closed
    assert not tools.closed

    second = Harness.load(
        write_config(tmp_path),
        session_id="injected",
        provider=FakeProvider([ModelResponse(content="again")]),
        store=store,
        delivery=FakeDelivery(),
        tools=tools,
    )
    resumed = await second.run("second")
    await second.close()
    assert resumed.turn == 2
    assert not store.closed
    assert not tools.closed


@pytest.mark.asyncio
async def test_harness_run_supports_stable_input_preview_and_closed_steer(
    tmp_path,
):
    provider = FakeProvider([ModelResponse(content="done")])
    harness = Harness.load(write_config(tmp_path), provider=provider)
    published = []

    class Sink:
        def publish(self, event):
            published.append(event)

    first = await harness.run("start", input_id="stable", preview=Sink())
    second = await harness.run("start", input_id="stable", preview=Sink())

    assert first == second
    assert len(provider.requests) == 1
    assert published
    assert (
        await harness.steer_result("closed")
    ).status == SteerStatus.TURN_CLOSED
    assert await harness.pending_inputs() == ()
    assert await harness.resource_locks() == frozenset()
    await harness.close()


@pytest.mark.asyncio
async def test_harness_resume_uses_shared_context_assembly(tmp_path):
    tools = ToolRegistry()
    tools.register(
        ToolSpec(
            "write", "Write", {"type": "object"}, approval=ApprovalPolicy("v1")
        ),
        lambda arguments, ctx: Completed("written"),
    )
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=(call("write"),),
                finish_reason=FinishReason.TOOL_CALLS,
            ),
            ModelResponse(content="done"),
        ]
    )
    harness = Harness.load(
        write_config(tmp_path), provider=provider, tools=tools
    )

    pending = await harness.run("start", input_id="initial")
    operation_id = next(
        event.payload["items"][0]["operation_id"]
        for event in await harness.store.load_recovery(harness.session_id)
        if event.event_type == EventType.APPROVAL_REQUESTED
    )
    outcome = await harness.resume(
        decisions={operation_id: True}, input_id="resume"
    )

    assert pending.status == TurnStatus.APPROVAL_PENDING
    assert outcome.status == TurnStatus.SUCCEEDED
    assert harness.delivery.messages[-1].content == "done"
    await harness.close()


@pytest.mark.asyncio
async def test_harness_retry_release_recover_and_delete(tmp_path):
    tools = ToolRegistry()
    attempts = []

    def write(arguments, ctx):
        attempts.append(arguments)
        if len(attempts) == 1:
            return UncertainHanging("unknown", resource_locks=("dynamic",))
        return Completed("done")

    tools.register(
        ToolSpec(
            "write", "Write", {"type": "object"}, effect=ToolEffect.IDEMPOTENT
        ),
        write,
    )
    store = InMemoryEventStore()
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=(call("write"),),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        ]
    )
    harness = Harness.load(
        write_config(tmp_path), provider=provider, store=store, tools=tools
    )

    blocked = await harness.run("start")
    operation_id = next(
        event.payload["operation_id"]
        for event in await store.load_recovery(harness.session_id)
        if event.event_type == EventType.TOOL_CALL
    )
    assert blocked.status == TurnStatus.BLOCKED
    assert await harness.resource_locks() == frozenset({"dynamic"})

    assert await harness.release_resource(
        "dynamic", actor="operator", evidence="verified"
    )
    reconciled = await harness.retry_operation(operation_id)
    recovered = await harness.recover(force=True)

    assert reconciled.status == TurnStatus.SUCCEEDED
    assert recovered.active_resource_locks == frozenset()
    await harness.delete_session()
    with pytest.raises(SessionDeletedError):
        await store.load_recovery(harness.session_id)
    await harness.close()


@pytest.mark.asyncio
async def test_harness_caches_and_closes_only_owned_provider(
    tmp_path, monkeypatch
):
    created = []

    class OwnedProvider(FakeProvider):
        def __init__(self):
            super().__init__(
                [ModelResponse(content="one"), ModelResponse(content="two")]
            )
            self.close_calls = 0

        async def close(self):
            self.close_calls += 1

    provider = OwnedProvider()

    def factory(**kwargs):
        created.append(kwargs)
        return provider

    monkeypatch.setattr("nextloop.harness.OpenAIProvider", factory)
    monkeypatch.setenv("NEXTLOOP_TEST_KEY", "secret")
    harness = Harness.load(write_config(tmp_path))

    await harness.run("first")
    await harness.run("second")
    await harness.close()

    assert len(created) == 1
    assert provider.close_calls == 1


@pytest.mark.parametrize(
    "fragment",
    ["output_reserve = 0", "pacing_step_interval = 0", "max_tool_calls = 0"],
)
def test_harness_accepts_legal_zero_loop_values(tmp_path, fragment):
    harness = Harness.load(write_config(tmp_path, f"[loop]\n{fragment}\n"))
    name = fragment.split(" =")[0]
    assert getattr(harness.spec.loop, name) == 0


def test_working_context_helpers_preserve_existing_marker_shape():
    message = make_working_context_message("  remember  ", scope="session")
    cleared = make_clear_working_context_message(scope="turn")

    assert message.content == "[WorkingContext · session]\nremember"
    assert message.provider_data["working_context"] == {
        "action": "set",
        "scope": "session",
    }
    assert cleared.content == "[WorkingContext cleared · turn]"
    assert cleared.provider_data["working_context"] == {
        "action": "clear",
        "scope": "turn",
    }
    with pytest.raises(ValueError, match="non-empty"):
        make_working_context_message(" ")
    with pytest.raises(ValueError, match="scope"):
        make_clear_working_context_message(scope="invalid")


@pytest.mark.asyncio
async def test_harness_run_matches_direct_agent_loop(tmp_path):
    harness_provider = FakeProvider([ModelResponse(content="done")])
    direct_provider = FakeProvider([ModelResponse(content="done")])
    harness = Harness.load(
        write_config(tmp_path), session_id="s", provider=harness_provider
    )
    direct_store = InMemoryEventStore()
    direct_delivery = FakeDelivery()

    harness_outcome = await harness.run("start", input_id="stable")
    direct_outcome = await AgentLoop().run(
        context(
            direct_store,
            direct_provider,
            with_result_reads(ToolRegistry(), direct_store),
            direct_delivery,
            initial_input="start",
            input_id="stable",
            config=LoopConfig(
                system_prompt="You are a helpful assistant.\n\n"
                "Available Skills (use skill_view to load instructions on demand):\n",
                retry_backoff_seconds=0,
            ),
        )
    )

    assert replace(harness_outcome, final_message_id=None) == replace(
        direct_outcome, final_message_id=None
    )
    assert [item.canonical_bytes() for item in harness_provider.requests] == [
        item.canonical_bytes() for item in direct_provider.requests
    ]
    assert [message.content for message in harness.delivery.messages] == [
        message.content for message in direct_delivery.messages
    ]
    await harness.close()


@pytest.mark.asyncio
async def test_owned_provider_close_failure_still_closes_owned_store(
    tmp_path, monkeypatch
):
    class FailingCloseProvider(FakeProvider):
        async def close(self):
            raise RuntimeError("provider close failed")

    provider = FailingCloseProvider([ModelResponse(content="done")])
    closed = []
    original_close = SQLiteEventStore.close

    def tracking_close(store):
        closed.append(store)
        return original_close(store)

    monkeypatch.setattr(SQLiteEventStore, "close", tracking_close)
    monkeypatch.setattr(
        "nextloop.harness.OpenAIProvider", lambda **kwargs: provider
    )
    monkeypatch.setenv("NEXTLOOP_TEST_KEY", "secret")
    harness = Harness.load(
        write_config(
            tmp_path, '[store]\ndriver = "sqlite"\npath = "events.sqlite3"'
        ),
        tools=ToolRegistry(),
    )
    await harness.run("start")

    with pytest.raises(RuntimeError, match="provider close failed"):
        await harness.close()

    assert len(closed) == 1


@pytest.mark.asyncio
async def test_harness_resume_matches_direct_agent_loop(tmp_path):
    def make_tools():
        tools = ToolRegistry()
        tools.register(
            ToolSpec(
                "write",
                "Write",
                {"type": "object"},
                approval=ApprovalPolicy("v1"),
            ),
            lambda arguments, ctx: Completed("written"),
        )
        return tools

    harness = Harness.load(
        write_config(tmp_path),
        session_id="s",
        provider=FakeProvider(
            [
                ModelResponse(
                    tool_calls=(call("write"),),
                    finish_reason=FinishReason.TOOL_CALLS,
                ),
                ModelResponse(content="done"),
            ]
        ),
        tools=make_tools(),
    )
    await harness.run("start", input_id="initial")
    operation_id = next(
        event.payload["items"][0]["operation_id"]
        for event in await harness.store.load_recovery("s")
        if event.event_type == EventType.APPROVAL_REQUESTED
    )
    harness_outcome = await harness.resume(
        decisions={operation_id: True}, input_id="resume"
    )

    store = InMemoryEventStore()
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=(call("write"),),
                finish_reason=FinishReason.TOOL_CALLS,
            ),
            ModelResponse(content="done"),
        ]
    )
    direct = AgentLoop()
    config = LoopConfig(
        system_prompt="You are a helpful assistant.\n\n"
        "Available Skills (use skill_view to load instructions on demand):\n",
        retry_backoff_seconds=0,
    )
    tools = with_result_reads(make_tools(), store)
    await direct.run(
        context(
            store,
            provider,
            tools,
            FakeDelivery(),
            input_id="initial",
            config=config,
        )
    )
    direct_operation_id = next(
        event.payload["items"][0]["operation_id"]
        for event in await store.load_recovery("s")
        if event.event_type == EventType.APPROVAL_REQUESTED
    )
    direct_outcome = await direct.resume(
        context(
            store,
            provider,
            tools,
            FakeDelivery(),
            input_id="resume",
            config=config,
        ),
        decisions={direct_operation_id: True},
    )

    assert replace(harness_outcome, final_message_id=None) == replace(
        direct_outcome, final_message_id=None
    )
    await harness.close()


@pytest.mark.asyncio
async def test_harness_retry_matches_direct_agent_loop(tmp_path):
    def make_tools(invocations):
        tools = ToolRegistry()

        def write(arguments, ctx):
            invocations.append(arguments)
            if len(invocations) == 1:
                return UncertainHanging("unknown", resource_locks=("dynamic",))
            return Completed("done")

        tools.register(
            ToolSpec(
                "write",
                "Write",
                {"type": "object"},
                effect=ToolEffect.IDEMPOTENT,
            ),
            write,
        )
        return tools

    harness_invocations = []
    harness = Harness.load(
        write_config(tmp_path),
        session_id="s",
        provider=FakeProvider(
            [
                ModelResponse(
                    tool_calls=(call("write"),),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            ]
        ),
        tools=make_tools(harness_invocations),
    )
    await harness.run("start", input_id="initial")
    operation_id = next(
        event.payload["operation_id"]
        for event in await harness.store.load_recovery("s")
        if event.event_type == EventType.TOOL_CALL
    )
    harness_outcome = await harness.retry_operation(
        operation_id, input_id="retry"
    )

    direct_invocations = []
    store = InMemoryEventStore()
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=(call("write"),),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        ]
    )
    direct = AgentLoop()
    config = LoopConfig(
        system_prompt="You are a helpful assistant.\n\n"
        "Available Skills (use skill_view to load instructions on demand):\n",
        retry_backoff_seconds=0,
    )
    tools = with_result_reads(make_tools(direct_invocations), store)
    await direct.run(
        context(
            store,
            provider,
            tools,
            FakeDelivery(),
            input_id="initial",
            config=config,
        )
    )
    direct_operation_id = next(
        event.payload["operation_id"]
        for event in await store.load_recovery("s")
        if event.event_type == EventType.TOOL_CALL
    )
    direct_outcome = await direct.retry_operation(
        context(
            store,
            provider,
            tools,
            FakeDelivery(),
            input_id="retry",
            config=config,
        ),
        direct_operation_id,
    )

    assert replace(harness_outcome, final_message_id=None) == replace(
        direct_outcome, final_message_id=None
    )
    assert len(harness_invocations) == len(direct_invocations) == 2
    await harness.close()


@pytest.mark.asyncio
async def test_harness_query_recovery_and_delete_match_public_direct_calls(
    tmp_path,
):
    store = InMemoryEventStore()
    harness = Harness.load(write_config(tmp_path), session_id="s", store=store)
    direct = AgentLoop()
    epoch, _, _ = await store.attach_writer("s")
    await store.append(
        "s",
        epoch,
        1,
        [
            NewEvent(
                EventType.INPUT_ACCEPTED,
                turn=1,
                step=0,
                payload={"input_id": "pending", "content": "later"},
            ),
            NewEvent(
                EventType.TOOL_RESULT,
                turn=1,
                step=1,
                payload={
                    "outcome": {
                        "kind": "uncertain_hanging",
                        "content": "unknown",
                        "resource_locks": ["dynamic"],
                    }
                },
            ),
        ],
    )

    assert await harness.pending_inputs() == await direct.pending_inputs(
        "s", store
    )
    assert await harness.resource_locks() == await direct.resource_locks(
        "s", store
    )
    assert await harness.steer_result("closed") == await direct.steer_result(
        "s", "closed"
    )
    assert await harness.release_resource(
        "dynamic", actor="operator", evidence="verified"
    )
    assert await direct.resource_locks("s", store) == frozenset()
    direct_recovery = await direct.recover(
        "s", store, FakeDelivery(), force=True
    )
    harness_recovery = await harness.recover(force=True)
    assert (
        direct_recovery.interrupted_turns == harness_recovery.interrupted_turns
    )
    assert (
        direct_recovery.active_resource_locks
        == harness_recovery.active_resource_locks
    )

    await harness.delete_session()
    await store.delete_session("s")
    with pytest.raises(SessionDeletedError):
        await direct.pending_inputs("s", store)
    await harness.close()
