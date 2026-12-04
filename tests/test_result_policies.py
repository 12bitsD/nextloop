from __future__ import annotations

import asyncio
import json

import pytest
from helpers import FakeDelivery, FakeProvider, call, config, context, registry
from jsonschema.exceptions import UnknownType

from nextloop import (
    AgentLoop,
    Completed,
    EventType,
    FinishReason,
    InMemoryEventStore,
    ModelResponse,
    SQLiteEventStore,
    ToolCall,
    ToolResultMode,
    ToolSpec,
    TurnStatus,
    with_result_reads,
)
from nextloop.events.outcome import (
    BatchAction,
    outcome_event,
    project_result_content,
    settle_outcomes,
)
from nextloop.execute.cancellation import await_with_cancel
from nextloop.execute.result_read import _read_handler, _read_spec
from nextloop.execute.tools import validate_calls


def page_parts(content):
    header, body = content.split("\n", 1)
    fields = dict(
        part.split("=", 1)
        for part in header.removeprefix("[Tool result page: ")
        .removesuffix("]")
        .split()
    )
    return fields, body


def test_result_projection_is_bounded_and_utf8_safe():
    content = "牢大" * 200
    projected = project_result_content(
        content, ToolResultMode.PREVIEW, "evt_test", 256
    )

    assert projected.startswith("[Tool result preview:")
    assert "event_id=evt_test" in projected
    assert "omitted_bytes=" in projected
    assert projected.encode("utf-8")
    assert content[:20] in projected
    assert content[-20:] in projected

    paged = project_result_content(
        content, ToolResultMode.PAGED, "evt_test", 256
    )
    assert "next_offset=" in paged
    assert "..." not in paged


@pytest.mark.asyncio
async def test_large_result_can_be_read_back_in_pages():
    full = "abcdef" * 100
    store = InMemoryEventStore()
    tools = with_result_reads(
        registry(read_handler=lambda arguments, ctx: full),
        store,
        page_bytes=256,
    )
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=(call(),), finish_reason=FinishReason.TOOL_CALLS
            ),
            ModelResponse(content="done"),
        ]
    )

    outcome = await AgentLoop().run(
        context(
            store,
            provider,
            tools,
            FakeDelivery(),
            config=config(tool_result_bytes=256),
        )
    )

    assert outcome.status == TurnStatus.SUCCEEDED
    assert len(provider.requests[1].messages[-1].content.encode("utf-8")) < len(
        full
    )
    result = next(
        item
        for item in await store.load_recovery("s")
        if item.event_type == EventType.TOOL_RESULT
    )
    assert result.payload["outcome"]["content"] == full
    assert result.event_id in provider.requests[1].messages[-1].content

    chunks = []
    offset = 0
    while True:
        # bits:allow(BCS007): Python has no brace blocks
        arguments = {
            "event_id": result.event_id,
            "offset": offset,
            "limit": 256,
        }
        page = await tools.execute(
            ToolCall("read", "read_tool_result", json.dumps(arguments)),
            arguments,
            session_id="s",
            turn=1,
            step=2,
            cancel=asyncio.Event(),
        )
        metadata, body = page_parts(page.content)
        chunks.append(body)
        if metadata["next_offset"] == "None":
            break
        offset = int(metadata["next_offset"])
    assert "".join(chunks) == full


@pytest.mark.asyncio
async def test_full_terminal_overflow_commits_result_but_never_delivers():
    delivery = FakeDelivery()
    store = InMemoryEventStore()
    provider = FakeProvider(
        [
            ModelResponse(
                tool_calls=(call("write"),),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        ]
    )
    tools = registry(
        write_handler=lambda arguments, ctx: Completed(
            "x" * 300, concludes_turn=True
        )
    )

    outcome = await AgentLoop().run(
        context(
            store,
            provider,
            tools,
            delivery,
            config=config(
                tool_result_bytes=128, tool_result_full_max_bytes=128
            ),
        )
    )

    assert outcome.status == TurnStatus.FAILED
    assert outcome.error == "tool_result_full_limit"
    assert delivery.messages == []
    results = [
        item
        for item in await store.load_recovery("s")
        if item.event_type == EventType.TOOL_RESULT
    ]
    assert results[0].payload["outcome"]["content"] == "x" * 300
    assert not any(
        item.event_type == EventType.FINAL_MESSAGE
        for item in await store.load_recovery("s")
    )


@pytest.mark.asyncio
async def test_read_result_survives_sqlite_reopen(tmp_path):
    path = str(tmp_path / "results.sqlite3")
    store = SQLiteEventStore(path)
    epoch, _, _ = await store.attach_writer("s")
    full = "hello" * 100
    result = outcome_event(
        ToolCall("c", "read", "{}"),
        Completed(full),
        turn=1,
        step=1,
    )
    await store.append("s", epoch, 1, [result])
    store.close()

    reopened = SQLiteEventStore(path)
    tools = with_result_reads(registry(), reopened, page_bytes=256)
    arguments = {"event_id": result.event_id, "offset": 0, "limit": 256}
    page = await tools.execute(
        ToolCall("read", "read_tool_result", json.dumps(arguments)),
        arguments,
        session_id="s",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    metadata, body = page_parts(page.content)
    assert body == full[:128]
    assert metadata["next_offset"] == "128"
    reopened.close()


def test_schema_cache_does_not_mix_different_schemas():
    string_spec = ToolSpec(
        "read",
        "Read",
        {"type": "object", "properties": {"path": {"type": "string"}}},
    )
    integer_spec = ToolSpec(
        "read",
        "Read",
        {"type": "object", "properties": {"path": {"type": "integer"}}},
    )
    call = ToolCall("c", "read", json.dumps({"path": "a.txt"}))

    assert validate_calls([call], {"read": string_spec})[1] == ()
    _, issues = validate_calls([call], {"read": integer_spec})

    assert len(issues) == 1
    assert "is not of type 'integer'" in issues[0].message


def test_invalid_schema_still_fails_on_first_validation():
    spec = ToolSpec("read", "Read", {"type": "not-a-type"})
    call = ToolCall("c", "read", "{}")

    with pytest.raises(UnknownType):
        validate_calls([call], {"read": spec})


@pytest.mark.parametrize("limit", [1, 32, 128])
def test_unrepresentable_preview_budget_is_rejected(limit):
    with pytest.raises(ValueError, match="metadata"):
        project_result_content(
            "x" * 3000, ToolResultMode.PREVIEW, "evt_test", limit
        )


@pytest.mark.parametrize("mode", [ToolResultMode.PREVIEW, ToolResultMode.PAGED])
@pytest.mark.parametrize("limit", [256, 512, 1024])
def test_projection_respects_total_model_visible_budget(mode, limit):
    projected = project_result_content("牢" * 1000, mode, "evt_test", limit)
    assert len(projected.encode("utf-8")) <= limit


@pytest.mark.asyncio
async def test_full_page_read_stays_within_full_limit():
    full = "x" * 512
    original = outcome_event(
        ToolCall("c", "read", "{}"), Completed(full), turn=1, step=1
    )
    store = InMemoryEventStore()
    epoch, _, _ = await store.attach_writer("s")
    await store.append("s", epoch, 1, [original])
    handler = _read_handler(store)
    response = await handler(
        {"event_id": original.event_id, "offset": 0, "limit": 256},
        type("Context", (), {"session_id": "s"})(),
    )
    decision = settle_outcomes(
        [
            (
                ToolCall("read", "read_tool_result", "{}"),
                _read_spec(256),
                response,
            )
        ],
        turn=1,
        step=2,
        pacing_step_interval=0,
        result_bytes=256,
        full_max_bytes=256,
    )

    assert len(response.content.encode("utf-8")) <= 256
    assert decision.action != BatchAction.FAILED


@pytest.mark.asyncio
async def test_read_rejects_limit_smaller_than_metadata_budget():
    store = InMemoryEventStore()
    handler = _read_handler(store)
    response = await handler(
        {"event_id": "missing", "offset": 0, "limit": 1},
        type("Context", (), {"session_id": "s"})(),
    )

    assert response.is_error
    assert json.loads(response.content)["error"] == "invalid_limit"
    assert _read_spec(256).parameters["properties"]["limit"]["minimum"] == 256


def test_custom_full_tool_cannot_bypass_limit_by_reusing_builtin_name():
    oversized = Completed("x" * 300)
    decision = settle_outcomes(
        [(ToolCall("c", "read_tool_result", "{}"), _read_spec(256), oversized)],
        turn=1,
        step=1,
        pacing_step_interval=0,
        result_bytes=256,
        full_max_bytes=256,
    )

    assert decision.action == BatchAction.FAILED


@pytest.mark.asyncio
async def test_pre_cancelled_operation_never_starts():
    invoked = []
    cancel = asyncio.Event()
    cancel.set()

    async def operation():
        invoked.append("started")
        return "unreachable"

    pending = operation()
    with pytest.raises(RuntimeError):
        await await_with_cancel(pending, cancel, RuntimeError)
    pending.close()
    assert invoked == []
