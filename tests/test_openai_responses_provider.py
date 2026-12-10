from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from nextloop import (
    CandidateRequest,
    FinishReason,
    Harness,
    Message,
    OpenAIResponsesProvider,
    ProviderError,
    ToolCall,
    ToolSpec,
)


def make_request(messages=None):
    return CandidateRequest(
        session_id="s",
        turn=1,
        step=1,
        messages=messages
        or (
            Message(role="system", content="be brief"),
            Message(role="user", content="hello"),
        ),
        tools=(
            ToolSpec(
                "read_file",
                "Read a file",
                {"type": "object", "properties": {"path": {"type": "string"}}},
            ),
        ),
    )


def sse(events: list[tuple[str, dict]]) -> bytes:
    return "".join(
        f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events
    ).encode()


def mock_transport(body: bytes, status: int = 200, headers=None, seen=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(
            status,
            content=body,
            headers=headers or {"content-type": "text/event-stream"},
        )

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_responses_stream_text_reasoning_tool_calls_and_usage():
    seen = []
    body = sse(
        [
            (
                "response.created",
                {"response": {"id": "resp_1", "status": "in_progress"}},
            ),
            (
                "response.reasoning_summary_text.delta",
                {"delta": "Need to read the file. "},
            ),
            (
                "response.reasoning_summary_text.delta",
                {"delta": "Checking path."},
            ),
            (
                "response.output_item.added",
                {
                    "output_index": 1,
                    "item": {
                        "type": "function_call",
                        "id": "fc_1",
                        "call_id": "call_abc",
                        "name": "read_file",
                        "arguments": "",
                    },
                },
            ),
            (
                "response.function_call_arguments.delta",
                {"output_index": 1, "delta": '{"pa'},
            ),
            (
                "response.function_call_arguments.delta",
                {"output_index": 1, "delta": 'th":"/tmp/a"}'},
            ),
            (
                "response.function_call_arguments.done",
                {"output_index": 1, "arguments": '{"path":"/tmp/a"}'},
            ),
            ("response.output_text.delta", {"delta": "Let me "}),
            ("response.output_text.delta", {"delta": "check."}),
            (
                "response.completed",
                {
                    "response": {
                        "id": "resp_1",
                        "status": "completed",
                        "usage": {
                            "input_tokens": 42,
                            "output_tokens": 11,
                            "input_tokens_details": {"cached_tokens": 30},
                        },
                    }
                },
            ),
        ]
    )
    previews = []
    async with httpx.AsyncClient(
        transport=mock_transport(body, seen=seen)
    ) as client:
        provider = OpenAIResponsesProvider(
            model_id="gpt-5",
            base_url="https://api.openai.com/v1",
            api_key="sk-test",
            http_client=client,
        )
        response = await provider.complete_with_preview(
            make_request(),
            attempt=1,
            cancel=asyncio.Event(),
            emit=previews.append,
        )

    assert response.content == "Let me check."
    assert response.finish_reason == FinishReason.TOOL_CALLS
    assert response.tool_calls == (
        ToolCall("call_abc", "read_file", '{"path":"/tmp/a"}'),
    )
    assert response.provider_data["reasoning_summary"] == (
        "Need to read the file. Checking path."
    )
    assert response.usage is not None
    assert response.usage.input_tokens == 42
    assert response.usage.output_tokens == 11
    assert response.usage.cached_input_tokens == 30

    sent = json.loads(seen[0].content)
    assert seen[0].url.path == "/v1/responses"
    assert sent["stream"] is True
    assert "messages" not in sent
    assert sent["input"] == [
        {
            "role": "system",
            "content": [{"type": "input_text", "text": "be brief"}],
        },
        {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
    ]
    assert sent["tools"] == [
        {
            "type": "function",
            "name": "read_file",
            "description": "Read a file",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
            },
        }
    ]
    channels = {p["channel"] for p in previews}
    assert {"content", "reasoning", "tool_call"} <= channels


@pytest.mark.asyncio
async def test_responses_multiturn_input_serialization_and_parallel_calls():
    seen = []
    messages = (
        Message(role="user", content="read two files"),
        Message(
            role="assistant",
            content="reading",
            tool_calls=(
                ToolCall("c1", "read_file", '{"path":"a"}'),
                ToolCall("c2", "read_file", '{"path":"b"}'),
            ),
        ),
        Message(role="tool", tool_call_id="c1", content="alpha"),
        Message(role="tool", tool_call_id="c2", content="beta"),
    )
    body = sse(
        [
            (
                "response.output_item.added",
                {
                    "output_index": 0,
                    "item": {
                        "type": "function_call",
                        "call_id": "c3",
                        "name": "read_file",
                    },
                },
            ),
            (
                "response.function_call_arguments.delta",
                {"output_index": 0, "delta": '{"path":"c"}'},
            ),
            (
                "response.output_item.added",
                {
                    "output_index": 1,
                    "item": {
                        "type": "function_call",
                        "call_id": "c4",
                        "name": "read_file",
                    },
                },
            ),
            (
                "response.function_call_arguments.delta",
                {"output_index": 1, "delta": '{"path":"d"}'},
            ),
            ("response.completed", {"response": {"status": "completed"}}),
        ]
    )
    async with httpx.AsyncClient(
        transport=mock_transport(body, seen=seen)
    ) as client:
        provider = OpenAIResponsesProvider(
            model_id="gpt-5",
            base_url="https://api.openai.com/v1/responses",
            api_key="sk-test",
            http_client=client,
        )
        response = await provider.complete(
            make_request(messages), attempt=1, cancel=asyncio.Event()
        )

    assert seen[0].url.path == "/v1/responses"
    assert response.tool_calls == (
        ToolCall("c3", "read_file", '{"path":"c"}'),
        ToolCall("c4", "read_file", '{"path":"d"}'),
    )
    sent_input = json.loads(seen[0].content)["input"]
    assert sent_input == [
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "read two files"}],
        },
        {
            "role": "assistant",
            "content": [{"type": "output_text", "text": "reading"}],
        },
        {
            "type": "function_call",
            "call_id": "c1",
            "name": "read_file",
            "arguments": '{"path":"a"}',
        },
        {
            "type": "function_call",
            "call_id": "c2",
            "name": "read_file",
            "arguments": '{"path":"b"}',
        },
        {"type": "function_call_output", "call_id": "c1", "output": "alpha"},
        {"type": "function_call_output", "call_id": "c2", "output": "beta"},
    ]


@pytest.mark.asyncio
async def test_responses_completed_only_gateway_reconciles_output():
    body = sse(
        [
            (
                "response.completed",
                {
                    "response": {
                        "status": "completed",
                        "output": [
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [
                                    {"type": "output_text", "text": "Hello "},
                                    {"type": "output_text", "text": "world"},
                                ],
                            },
                            {
                                "type": "function_call",
                                "call_id": "call_full",
                                "name": "read_file",
                                "arguments": '{"path":"x"}',
                            },
                        ],
                        "usage": {"input_tokens": 5, "output_tokens": 2},
                    }
                },
            )
        ]
    )
    async with httpx.AsyncClient(transport=mock_transport(body)) as client:
        provider = OpenAIResponsesProvider(
            model_id="gpt-5",
            base_url="https://api.openai.com/v1",
            api_key="sk-test",
            http_client=client,
        )
        response = await provider.complete(
            make_request(), attempt=1, cancel=asyncio.Event()
        )
    assert response.content == "Hello world"
    assert response.finish_reason == FinishReason.TOOL_CALLS
    assert response.tool_calls == (
        ToolCall("call_full", "read_file", '{"path":"x"}'),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("max_output_tokens", FinishReason.LENGTH),
        ("content_filter", FinishReason.CONTENT_FILTER),
    ],
)
async def test_responses_incomplete_maps_finish_reason(reason, expected):
    body = sse(
        [
            ("response.output_text.delta", {"delta": "partial answer"}),
            (
                "response.incomplete",
                {
                    "response": {
                        "status": "incomplete",
                        "incomplete_details": {"reason": reason},
                    }
                },
            ),
        ]
    )
    async with httpx.AsyncClient(transport=mock_transport(body)) as client:
        provider = OpenAIResponsesProvider(
            model_id="gpt-5",
            base_url="https://api.openai.com/v1",
            api_key="sk-test",
            http_client=client,
        )
        response = await provider.complete(
            make_request(), attempt=1, cancel=asyncio.Event()
        )
    assert response.content == "partial answer"
    assert response.finish_reason == expected


@pytest.mark.asyncio
async def test_responses_error_retryability_depends_on_partial_output():
    early = sse(
        [
            (
                "response.failed",
                {
                    "response": {
                        "status": "failed",
                        "error": {"message": "overloaded"},
                    }
                },
            )
        ]
    )
    late = sse(
        [
            ("response.output_text.delta", {"delta": "half"}),
            ("error", {"error": {"message": "connection reset"}}),
        ]
    )
    async with httpx.AsyncClient(transport=mock_transport(early)) as client:
        provider = OpenAIResponsesProvider(
            model_id="gpt-5",
            base_url="https://api.openai.com/v1",
            api_key="sk-test",
            http_client=client,
        )
        with pytest.raises(ProviderError) as exc_info:
            await provider.complete(
                make_request(), attempt=1, cancel=asyncio.Event()
            )
        assert exc_info.value.retryable is True
        assert exc_info.value.partial_output is False

    async with httpx.AsyncClient(transport=mock_transport(late)) as client:
        provider = OpenAIResponsesProvider(
            model_id="gpt-5",
            base_url="https://api.openai.com/v1",
            api_key="sk-test",
            http_client=client,
        )
        with pytest.raises(ProviderError) as exc_info:
            await provider.complete(
                make_request(), attempt=1, cancel=asyncio.Event()
            )
        assert exc_info.value.retryable is False
        assert exc_info.value.partial_output is True


@pytest.mark.asyncio
async def test_responses_http_error_and_truncated_stream_and_reserved_input():
    async with httpx.AsyncClient(
        transport=mock_transport(
            b'{"error":"unavailable"}',
            status=503,
            headers={"retry-after": "1.5"},
        )
    ) as client:
        provider = OpenAIResponsesProvider(
            model_id="gpt-5",
            base_url="https://api.openai.com/v1",
            api_key="sk-test",
            http_client=client,
        )
        with pytest.raises(ProviderError) as exc_info:
            await provider.complete(
                make_request(), attempt=1, cancel=asyncio.Event()
            )
        assert exc_info.value.retryable is True
        assert exc_info.value.code == "503"
        assert exc_info.value.retry_after_seconds == 1.5

        with pytest.raises(
            ProviderError, match="parameter 'input' is reserved"
        ):
            await provider.complete(
                CandidateRequest(
                    session_id="s",
                    turn=1,
                    step=1,
                    messages=(Message(role="user", content="hi"),),
                    tools=(),
                    parameters={"input": "override"},
                ),
                attempt=1,
                cancel=asyncio.Event(),
            )

    truncated = sse([("response.output_text.delta", {"delta": "abc"})])
    async with httpx.AsyncClient(transport=mock_transport(truncated)) as client:
        provider = OpenAIResponsesProvider(
            model_id="gpt-5",
            base_url="https://api.openai.com/v1",
            api_key="sk-test",
            http_client=client,
        )
        with pytest.raises(
            ProviderError, match="before a terminal event"
        ) as exc_info:
            await provider.complete(
                make_request(), attempt=1, cancel=asyncio.Event()
            )
        assert exc_info.value.retryable is False
        assert exc_info.value.partial_output is True


@pytest.mark.asyncio
async def test_responses_cancellation_mid_stream():
    cancel = asyncio.Event()
    body = sse(
        [
            ("response.output_text.delta", {"delta": "first"}),
            ("response.output_text.delta", {"delta": "second"}),
        ]
    )

    def emit(_event):
        cancel.set()

    async with httpx.AsyncClient(transport=mock_transport(body)) as client:
        provider = OpenAIResponsesProvider(
            model_id="gpt-5",
            base_url="https://api.openai.com/v1",
            api_key="sk-test",
            http_client=client,
        )
        response = await provider.complete_with_preview(
            make_request(), attempt=1, cancel=cancel, emit=emit
        )
    assert response.finish_reason == FinishReason.CANCELLED
    assert response.content == "first"


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["openai-responses", "openai_responses"])
async def test_harness_runs_openai_responses_protocol_end_to_end(
    tmp_path, monkeypatch, protocol
):
    monkeypatch.setenv("TEST_RESPONSES_KEY", "sk-test")
    body = sse(
        [
            ("response.output_text.delta", {"delta": "Hello "}),
            ("response.output_text.delta", {"delta": "from Responses"}),
            (
                "response.completed",
                {
                    "response": {
                        "status": "completed",
                        "usage": {"input_tokens": 7, "output_tokens": 4},
                    }
                },
            ),
        ]
    )
    created = []

    def factory(**kwargs):
        provider = OpenAIResponsesProvider(
            **kwargs,
            http_client=httpx.AsyncClient(transport=mock_transport(body)),
        )
        created.append(provider)
        return provider

    monkeypatch.setattr("nextloop.harness.OpenAIResponsesProvider", factory)
    config = tmp_path / "harness.toml"
    config.write_text(
        f"""
schema = "nextloop.harness/v1"
min_nextloop = "1.3.0"

[provider]
protocol = "{protocol}"
model_id = "gpt-5"
base_url = "https://api.openai.com/v1"
api_key_env = "TEST_RESPONSES_KEY"
""",
        encoding="utf-8",
    )
    harness = Harness.load(config)
    assert harness.spec.provider.protocol == "openai-responses"
    outcome = await harness.run("hi")
    await harness.close()

    assert outcome.content == "Hello from Responses"
    assert len(created) == 1


@pytest.mark.asyncio
async def test_responses_partial_output_never_retries_on_truncation_or_transport_error():
    truncated = sse([("response.output_text.delta", {"delta": "half"})])

    class BrokenMidStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield truncated
            raise httpx.ReadError("connection reset")

    for stream in (None, BrokenMidStream()):
        if stream is None:
            transport = mock_transport(truncated)
        else:

            def handler(
                _req: httpx.Request, body_stream=stream
            ) -> httpx.Response:
                return httpx.Response(
                    200,
                    stream=body_stream,
                    headers={"content-type": "text/event-stream"},
                )

            transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = OpenAIResponsesProvider(
                model_id="gpt-5",
                base_url="https://api.openai.com/v1",
                api_key="sk-test",
                http_client=client,
            )
            with pytest.raises(ProviderError) as exc_info:
                await provider.complete(
                    make_request(), attempt=1, cancel=asyncio.Event()
                )
            assert exc_info.value.retryable is False
            assert exc_info.value.partial_output is True


@pytest.mark.asyncio
async def test_responses_null_output_index_and_item_id_compact_tool_indices():
    body = sse(
        [
            (
                "response.output_item.added",
                {
                    "output_index": 0,
                    "item": {"type": "reasoning", "id": "rs_1"},
                },
            ),
            (
                "response.output_item.added",
                {
                    "output_index": None,
                    "item": {
                        "type": "function_call",
                        "id": "fc_1",
                        "call_id": "call_1",
                        "name": "read_file",
                    },
                },
            ),
            (
                "response.function_call_arguments.delta",
                {
                    "output_index": None,
                    "item_id": "fc_1",
                    "delta": '{"path":"a"}',
                },
            ),
            (
                "response.output_item.added",
                {
                    "output_index": None,
                    "item": {
                        "type": "function_call",
                        "id": "fc_2",
                        "call_id": "call_2",
                        "name": "read_file",
                    },
                },
            ),
            (
                "response.function_call_arguments.delta",
                {
                    "output_index": None,
                    "item_id": "fc_2",
                    "delta": '{"path":"b"}',
                },
            ),
            ("response.completed", {"response": {"status": "completed"}}),
        ]
    )
    previews = []
    async with httpx.AsyncClient(transport=mock_transport(body)) as client:
        provider = OpenAIResponsesProvider(
            model_id="gpt-5",
            base_url="https://api.openai.com/v1",
            api_key="sk-test",
            http_client=client,
        )
        response = await provider.complete_with_preview(
            make_request(),
            attempt=1,
            cancel=asyncio.Event(),
            emit=previews.append,
        )
    assert response.tool_calls == (
        ToolCall("call_1", "read_file", '{"path":"a"}'),
        ToolCall("call_2", "read_file", '{"path":"b"}'),
    )
    arg_previews = [
        p
        for p in previews
        if p["channel"] == "tool_call" and "arguments_delta" in p
    ]
    assert [p["index"] for p in arg_previews] == [0, 1]
    assert response.tool_calls[arg_previews[0]["index"]].call_id == "call_1"
    assert response.tool_calls[arg_previews[1]["index"]].call_id == "call_2"


@pytest.mark.asyncio
async def test_responses_cancellation_preserves_emitted_tool_calls_and_refusal():
    cancel = asyncio.Event()
    body = sse(
        [
            ("response.refusal.delta", {"delta": "cannot "}),
            (
                "response.output_item.added",
                {
                    "output_index": 2,
                    "item": {
                        "type": "function_call",
                        "call_id": "c1",
                        "name": "read_file",
                    },
                },
            ),
            (
                "response.function_call_arguments.delta",
                {"output_index": 2, "delta": '{"path":"x"}'},
            ),
            ("response.output_text.delta", {"delta": "later"}),
        ]
    )

    def emit(event):
        if event["channel"] == "tool_call" and "arguments_delta" in event:
            cancel.set()

    async with httpx.AsyncClient(transport=mock_transport(body)) as client:
        provider = OpenAIResponsesProvider(
            model_id="gpt-5",
            base_url="https://api.openai.com/v1",
            api_key="sk-test",
            http_client=client,
        )
        response = await provider.complete_with_preview(
            make_request(), attempt=1, cancel=cancel, emit=emit
        )
    assert response.finish_reason == FinishReason.CANCELLED
    assert response.refusal == "cannot "
    assert response.tool_calls == (ToolCall("c1", "read_file", '{"path":"x"}'),)
