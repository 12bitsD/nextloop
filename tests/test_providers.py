from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from nextloop import (
    AnthropicProvider,
    CandidateRequest,
    FinishReason,
    Message,
    OpenAIProvider,
    ProviderError,
    ToolCall,
    ToolSpec,
)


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


class BrokenStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b'{"error":'
        raise httpx.ReadError("connection lost mid-error-body")


@pytest.mark.asyncio
async def test_openai_sse_text_tool_calls_and_usage():
    chunks = [
        openai_chunk(
            {
                "content": "Hel",
                "reasoning_content": "analysis",
                "reasoning_signature": "signed-reasoning",
                "continuation_token": "continue-openai",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "c1",
                        "function": {"name": "read", "arguments": '{"pa'},
                    }
                ],
            }
        ),
        openai_chunk(
            {
                "content": "lo",
                "tool_calls": [
                    {"index": 0, "function": {"arguments": 'th":"x"}'}}
                ],
            },
            "tool_calls",
        ),
        {
            "choices": [],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 3,
                "prompt_tokens_details": {"cached_tokens": 8},
            },
        },
    ]
    body = (
        "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
        + "data: [DONE]\n\n"
    )

    def handler(request):
        payload = json.loads(request.content)
        assert payload["model"] == "test-model"
        assert payload["stream"] is True
        assert payload["tools"][0]["function"]["name"] == "read"
        return httpx.Response(200, text=body)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenAIProvider(
        model_id="test-model",
        base_url="https://provider.test/v1",
        api_key="secret",
        http_client=client,
    )
    response = await provider.complete(
        request(), attempt=1, cancel=asyncio.Event()
    )
    assert response.content == "Hello"
    assert response.finish_reason == FinishReason.TOOL_CALLS
    assert response.tool_calls == (ToolCall("c1", "read", '{"path":"x"}'),)
    assert response.usage.input_tokens == 10
    assert response.usage.cached_input_tokens == 8
    assert response.provider_data["reasoning_content"] == "analysis"
    assert response.provider_data["reasoning_signature"] == "signed-reasoning"
    projected = provider._message(
        Message(
            role="assistant",
            content="checking",
            tool_calls=response.tool_calls,
            provider_data={
                **response.provider_data,
                "working_context": {"action": "internal"},
            },
        )
    )
    assert projected["reasoning_content"] == "analysis"
    assert projected["reasoning_signature"] == "signed-reasoning"
    assert projected["continuation_token"] == "continue-openai"
    assert "working_context" not in projected
    await client.aclose()

    reasoning_body = 'data: {"choices":[{"delta":{"reasoning_content":"private-analysis"}}]}\n\n'
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, text=reasoning_body)
        )
    )
    provider = OpenAIProvider(
        model_id="test-model",
        base_url="https://provider.test/v1",
        api_key="secret",
        http_client=client,
    )
    with pytest.raises(ProviderError) as caught:
        await provider.complete(request(), attempt=1, cancel=asyncio.Event())
    assert caught.value.partial_output is True
    await client.aclose()


@pytest.mark.asyncio
async def test_anthropic_sse_tool_use_and_wire_projection():
    events = [
        ("message_start", {"message": {"usage": {"input_tokens": 12}}}),
        (
            "content_block_start",
            {"index": 0, "content_block": {"type": "text", "text": "Hello"}},
        ),
        (
            "content_block_start",
            {
                "index": 1,
                "content_block": {
                    "type": "tool_use",
                    "id": "c1",
                    "name": "read",
                    "input": {},
                },
            },
        ),
        (
            "content_block_delta",
            {
                "index": 1,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": '{"path":',
                },
            },
        ),
        (
            "content_block_delta",
            {
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": '"x"}'},
            },
        ),
        (
            "message_delta",
            {
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 4},
            },
        ),
        ("message_stop", {}),
    ]
    body = "".join(
        f"event: {name}\ndata: {json.dumps(payload)}\n\n"
        for name, payload in events
    )

    def handler(request):
        payload = json.loads(request.content)
        assert payload["system"] == [
            {
                "type": "text",
                "text": "system",
                "cache_control": {"type": "ephemeral"},
            }
        ]
        assert payload["tools"][0]["input_schema"]["type"] == "object"
        assert payload["messages"][-1]["role"] == "user"
        assert payload["messages"][-1]["content"][0]["type"] == "tool_result"
        assert payload["messages"][-1]["content"][0]["cache_control"] == {
            "type": "ephemeral"
        }
        return httpx.Response(200, text=body)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = AnthropicProvider(
        model_id="test-model",
        base_url="https://provider.test",
        api_key="secret",
        http_client=client,
    )
    messages = (
        Message(role="system", content="system"),
        Message(
            role="assistant",
            content="checking",
            tool_calls=(ToolCall("c1", "read", '{"path":"x"}'),),
        ),
        Message(
            role="tool", content="file body", tool_call_id="c1", name="read"
        ),
    )
    response = await provider.complete(
        request(messages), attempt=1, cancel=asyncio.Event()
    )
    assert response.content == "Hello"
    assert response.finish_reason == FinishReason.TOOL_CALLS
    assert response.tool_calls == (ToolCall("c1", "read", '{"path":"x"}'),)
    assert response.usage.input_tokens == 12
    assert response.usage.output_tokens == 4
    thinking_events = [
        (
            "message_start",
            {
                "message": {
                    "usage": {"input_tokens": 3},
                    "continuation_token": "continue-anthropic",
                    "internal_secret": "do-not-send",
                    "logprobs": [0.1],
                }
            },
        ),
        (
            "content_block_start",
            {
                "index": 0,
                "content_block": {
                    "type": "thinking",
                    "thinking": "analysis",
                    "internal_block_field": "do-not-send",
                },
            },
        ),
        (
            "content_block_delta",
            {
                "index": 0,
                "delta": {
                    "type": "signature_delta",
                    "signature": "signed-thinking",
                },
            },
        ),
        ("message_delta", {"delta": {"stop_reason": "end_turn"}}),
        ("message_stop", {}),
    ]
    thinking_body = "".join(
        f"event: {name}\ndata: {json.dumps(payload)}\n\n"
        for name, payload in thinking_events
    )
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, text=thinking_body)
        )
    )
    provider = AnthropicProvider(
        model_id="test-model",
        base_url="https://provider.test",
        api_key="secret",
        http_client=client,
    )
    thinking = await provider.complete(
        request(), attempt=1, cancel=asyncio.Event()
    )
    block = thinking.provider_data["thinking_blocks"][0]
    assert block["type"] == "thinking"
    assert block["thinking"] == "analysis"
    assert block["signature"] == "signed-thinking"
    projected = provider._messages(
        (
            Message(
                role="assistant",
                content="next",
                provider_data={
                    **thinking.provider_data,
                    "working_context": {"action": "internal"},
                },
            ),
        )
    )
    assert projected[0]["content"][0] == block
    assert projected[0]["content"][1] == {"type": "text", "text": "next"}
    assert projected[0]["continuation_token"] == "continue-anthropic"
    assert "working_context" not in projected[0]
    assert "internal_secret" not in thinking.provider_data
    assert "logprobs" not in thinking.provider_data
    assert "internal_block_field" not in block
    await client.aclose()

    missing_signature_events = [
        event for event in thinking_events if event[0] != "content_block_delta"
    ]
    missing_body = "".join(
        f"event: {name}\ndata: {json.dumps(payload)}\n\n"
        for name, payload in missing_signature_events
    )
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, text=missing_body)
        )
    )
    provider = AnthropicProvider(
        model_id="test-model",
        base_url="https://provider.test",
        api_key="secret",
        http_client=client,
    )
    with pytest.raises(ProviderError) as caught:
        await provider.complete(request(), attempt=1, cancel=asyncio.Event())
    assert caught.value.partial_output is True
    await client.aclose()


@pytest.mark.asyncio
async def test_anthropic_stream_error_preserves_partial_evidence():
    body = (
        "event: content_block_start\n"
        'data: {"index":0,"content_block":{"type":"text","text":"partial"}}\n\n'
        'event: error\ndata: {"error":{"type":"overloaded_error","message":"busy"}}\n\n'
    )
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, text=body)
        )
    )
    provider = AnthropicProvider(
        model_id="test-model",
        base_url="https://provider.test",
        api_key="secret",
        http_client=client,
    )
    with pytest.raises(ProviderError) as caught:
        await provider.complete(request(), attempt=1, cancel=asyncio.Event())
    assert caught.value.retryable is True
    assert caught.value.partial_output is True
    assert caught.value.code == "overloaded_error"
    await client.aclose()


@pytest.mark.asyncio
async def test_provider_http_error_body_is_bounded_and_classified():
    for provider_class in (OpenAIProvider, AnthropicProvider):
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    500, text="x" * (64 * 1024 + 100)
                )
            )
        )
        provider = provider_class(
            model_id="test-model",
            base_url="https://provider.test/v1",
            api_key="secret",
            http_client=client,
        )

        with pytest.raises(ProviderError) as caught:
            await provider.complete(
                request(), attempt=1, cancel=asyncio.Event()
            )

        assert caught.value.retryable is True
        assert caught.value.code == "500"
        assert len(str(caught.value)) <= 64 * 1024 + 128
        assert "[truncated]" in str(caught.value)
        await client.aclose()

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(429, json={"error": "rate limited"})
        )
    )
    provider = OpenAIProvider(
        model_id="test-model",
        base_url="https://provider.test/v1",
        api_key="secret",
        http_client=client,
    )
    with pytest.raises(ProviderError) as caught:
        await provider.complete(request(), attempt=1, cancel=asyncio.Event())
    assert caught.value.retryable is True
    assert caught.value.partial_output is False
    assert caught.value.code == "429"
    assert "[truncated]" not in str(caught.value)
    await client.aclose()

    for provider_class in (OpenAIProvider, AnthropicProvider):
        for status, retryable in ((400, False), (429, True), (500, True)):
            client = httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda request, status=status: httpx.Response(
                        status, stream=BrokenStream()
                    )
                )
            )
            provider = provider_class(
                model_id="test-model",
                base_url="https://provider.test/v1",
                api_key="secret",
                http_client=client,
            )
            with pytest.raises(ProviderError) as caught:
                await provider.complete(
                    request(), attempt=1, cancel=asyncio.Event()
                )
            assert caught.value.retryable is retryable
            assert caught.value.code == str(status)
            assert "connection lost mid-error-body" in str(caught.value)
            await client.aclose()


def anthropic_text_sse():
    return (
        'event: message_start\ndata: {"message":{"usage":{"input_tokens":5}}}\n\n'
        'event: content_block_start\ndata: {"index":0,"content_block":{"type":"text","text":"ok"}}\n\n'
        'event: message_delta\ndata: {"delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}\n\n'
        "event: message_stop\ndata: {}\n\n"
    )


@pytest.mark.asyncio
async def test_anthropic_places_bounded_breakpoints_on_recent_user_messages():
    captured = {}

    def handler(http_request):
        captured.update(json.loads(http_request.content))
        return httpx.Response(200, text=anthropic_text_sse())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = AnthropicProvider(
        model_id="claude",
        base_url="https://provider.test",
        api_key="secret",
        http_client=client,
    )
    messages = (
        Message(role="system", content="sys"),
        Message(role="user", content="u1"),
        Message(role="assistant", content="a1"),
        Message(role="user", content="u2"),
        Message(role="assistant", content="a2"),
        Message(role="user", content="u3"),
        Message(role="assistant", content="a3"),
        Message(role="tool", content="result4", tool_call_id="c4", name="read"),
    )
    await provider.complete(
        request(messages), attempt=1, cancel=asyncio.Event()
    )
    ephemeral = {"type": "ephemeral"}
    assert captured["system"][0]["cache_control"] == ephemeral
    assert captured["messages"][0]["content"] == "u1"
    for index in (2, 4, 6):
        assert (
            captured["messages"][index]["content"][-1]["cache_control"]
            == ephemeral
        )
    for index in (1, 3, 5):
        assert all(
            "cache_control" not in block
            for block in captured["messages"][index]["content"]
        )
    breakpoint_count = sum(
        1
        for block in [
            *captured["system"],
            *captured["tools"],
            *(
                block
                for message in captured["messages"]
                for block in (
                    message["content"]
                    if isinstance(message["content"], list)
                    else []
                )
            ),
        ]
        if "cache_control" in block
    )
    assert breakpoint_count == 4
    await client.aclose()


@pytest.mark.asyncio
async def test_anthropic_marks_last_tool_when_system_prompt_is_empty():
    captured = {}

    def handler(http_request):
        captured.update(json.loads(http_request.content))
        return httpx.Response(200, text=anthropic_text_sse())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = AnthropicProvider(
        model_id="claude",
        base_url="https://provider.test",
        api_key="secret",
        http_client=client,
    )
    candidate = CandidateRequest(
        session_id="s",
        turn=1,
        step=1,
        messages=(Message(role="user", content="hello"),),
        tools=(
            ToolSpec("read", "Read", {"type": "object"}),
            ToolSpec("write", "Write", {"type": "object"}),
        ),
    )
    await provider.complete(candidate, attempt=1, cancel=asyncio.Event())
    assert "system" not in captured
    assert "cache_control" not in captured["tools"][0]
    assert captured["tools"][1]["cache_control"] == {"type": "ephemeral"}
    await client.aclose()
