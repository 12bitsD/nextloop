from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from ..contracts import (
    CandidateRequest,
    FinishReason,
    Message,
    ModelResponse,
    ModelUsage,
    ProviderError,
    ToolCall,
)
from ._http import SSEProvider
from ._parameters import build_wire_parameters
from ._sse import data_events, read_error_text


class AnthropicProvider(SSEProvider):
    def __init__(
        self,
        *,
        model_id: str,
        base_url: str,
        api_key: str,
        default_parameters: Mapping[str, Any] | None = None,
        timeout_seconds: float = 60.0,
        http_client: httpx.AsyncClient | None = None,
        anthropic_version: str = "2023-06-01",
    ) -> None:
        super().__init__(
            model_id=model_id,
            base_url=base_url,
            api_key=api_key,
            default_parameters=default_parameters,
            timeout_seconds=timeout_seconds,
            http_client=http_client,
        )
        self.anthropic_version = anthropic_version

    # bits:explain(BCS003): SSE state; split scatters state; keep protocol
    async def _complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> ModelResponse:
        system = "\n\n".join(
            message.content
            for message in request.messages
            if message.role == "system"
        )
        parameters = build_wire_parameters(
            self.default_parameters, request.parameters
        )
        body = {
            **parameters,
            "model": self.model_id,
            "messages": self._messages(request.messages),
            "stream": True,
        }
        if system:
            body["system"] = [
                {
                    "type": "text",
                    "text": system,
                    "cache_control": {"type": "ephemeral"},
                }
            ]
        if request.tools:
            tools: list[dict[str, Any]] = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": dict(tool.parameters),
                }
                for tool in request.tools
            ]
            if not system:
                tools[-1]["cache_control"] = {"type": "ephemeral"}
            body["tools"] = tools
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": self.anthropic_version,
            "Content-Type": "application/json",
        }
        client = await self._clients.client()
        text_blocks: dict[int, list[str]] = {}
        tool_blocks: dict[int, dict[str, Any]] = {}
        finish_reason: FinishReason | None = None
        input_tokens = None
        output_tokens = None
        cached_input_tokens = None
        message_stopped = False
        thinking_blocks: dict[int, dict[str, Any]] = {}
        thinking_parts: dict[int, list[str]] = {}
        signature_parts: dict[int, list[str]] = {}
        provider_data: dict[str, Any] = {}
        try:
            async with client.stream(
                "POST", self._endpoint(), json=body, headers=headers
            ) as response:
                if response.status_code >= 400:
                    error_text = await read_error_text(response)
                    raise ProviderError(
                        f"Anthropic HTTP {response.status_code}: {error_text}",
                        retryable=self.is_retryable_status(
                            response.status_code
                        ),
                        code=str(response.status_code),
                        retry_after_seconds=self.parse_retry_after(
                            response.headers
                        ),
                    )
                async for event, data in data_events(response):
                    # bits:allow(BCS007): Python has no brace blocks
                    if cancel.is_set():
                        return ModelResponse(
                            content=self._text(text_blocks),
                            finish_reason=FinishReason.CANCELLED,
                        )
                    payload = json.loads(data)
                    if event == "message_start":
                        message = payload.get("message", {})
                        usage = message.get("usage", {})
                        input_tokens = usage.get("input_tokens", input_tokens)
                        cached = (usage.get("cache_read_input_tokens") or 0) + (
                            usage.get("cache_creation_input_tokens") or 0
                        )
                        if cached:
                            cached_input_tokens = cached
                        for key in (
                            "continuation_token",
                            "continuation_tokens",
                        ):
                            if key in message:
                                provider_data[key] = message[key]
                    elif event == "content_block_start":
                        index = int(payload["index"])
                        block = payload["content_block"]
                        if block["type"] == "text":
                            text = str(block.get("text", ""))
                            text_blocks[index] = [text]
                            if emit is not None and text:
                                emit({"channel": "content", "delta": text})
                        elif block["type"] == "thinking":
                            thinking_parts[index] = [
                                str(block.get("thinking", ""))
                            ]
                            thinking_blocks[index] = {
                                "type": "thinking",
                                "thinking": "",
                            }
                            if "signature" in block:
                                signature_parts[index] = [
                                    str(block["signature"])
                                ]
                        elif block["type"] == "redacted_thinking":
                            thinking_blocks[index] = {
                                "type": "redacted_thinking",
                                "data": str(block["data"]),
                            }
                        elif block["type"] == "tool_use":
                            arguments = (
                                json.dumps(
                                    block["input"], separators=(",", ":")
                                )
                                if block.get("input")
                                else ""
                            )
                            tool_blocks[index] = {
                                "id": block["id"],
                                "name": block["name"],
                                "arg_parts": [arguments],
                            }
                            if emit is not None:
                                emit(
                                    {
                                        "channel": "tool_call",
                                        "index": index,
                                        "call_id": str(block["id"]),
                                        "name_delta": str(block["name"]),
                                        "arguments_delta": arguments,
                                    }
                                )
                    elif event == "content_block_delta":
                        index = int(payload["index"])
                        delta = payload["delta"]
                        if delta["type"] == "thinking_delta":
                            thinking_parts.setdefault(index, []).append(
                                str(delta["thinking"])
                            )
                            if emit is not None:
                                emit(
                                    {
                                        "channel": "reasoning",
                                        "delta": str(delta["thinking"]),
                                    }
                                )
                        elif delta["type"] == "signature_delta":
                            signature_parts.setdefault(index, []).append(
                                str(delta["signature"])
                            )
                        elif delta["type"] == "text_delta":
                            text_blocks.setdefault(index, []).append(
                                delta["text"]
                            )
                            if emit is not None:
                                emit(
                                    {
                                        "channel": "content",
                                        "delta": str(delta["text"]),
                                    }
                                )
                        elif delta["type"] == "input_json_delta":
                            tool_blocks[index]["arg_parts"].append(
                                str(delta["partial_json"])
                            )
                            if emit is not None:
                                emit(
                                    {
                                        "channel": "tool_call",
                                        "index": index,
                                        "arguments_delta": str(
                                            delta["partial_json"]
                                        ),
                                    }
                                )
                    elif event == "message_delta":
                        delta_payload = payload.get("delta", {})
                        for key in (
                            "continuation_token",
                            "continuation_tokens",
                        ):
                            if key in delta_payload:
                                provider_data[key] = delta_payload[key]
                        stop_reason = delta_payload.get("stop_reason")
                        if stop_reason is not None:
                            mapped = self._finish_reason(stop_reason)
                            if mapped is None:
                                raise ProviderError(
                                    f"Anthropic stream returned unknown stop reason: {stop_reason}",
                                    partial_output=bool(
                                        text_blocks
                                        or tool_blocks
                                        or thinking_blocks
                                        or provider_data
                                    ),
                                )
                            finish_reason = mapped
                        output_tokens = payload.get("usage", {}).get(
                            "output_tokens", output_tokens
                        )
                    elif event == "message_stop":
                        message_stopped = True
                    elif event == "error":
                        error = payload.get("error", {})
                        raise ProviderError(
                            f"Anthropic stream error: {error}",
                            retryable=error.get("type")
                            in ("overloaded_error", "rate_limit_error"),
                            partial_output=bool(
                                text_blocks
                                or tool_blocks
                                or thinking_blocks
                                or provider_data
                            ),
                            code=error.get("type"),
                        )
            if not message_stopped:
                raise ProviderError(
                    "Anthropic stream ended before message_stop",
                    retryable=True,
                    partial_output=bool(
                        text_blocks
                        or tool_blocks
                        or thinking_blocks
                        or provider_data
                    ),
                )
            if finish_reason is None:
                raise ProviderError(
                    "Anthropic stream completed without a stop reason",
                    partial_output=bool(
                        text_blocks
                        or tool_blocks
                        or thinking_blocks
                        or provider_data
                    ),
                )
            for index, parts in thinking_parts.items():
                if index in thinking_blocks:
                    thinking_blocks[index]["thinking"] = "".join(parts)
            for index, parts in signature_parts.items():
                if index in thinking_blocks:
                    thinking_blocks[index]["signature"] = "".join(parts)
            if any(
                block["type"] == "thinking" and not block.get("signature")
                for block in thinking_blocks.values()
            ):
                raise ProviderError(
                    "Anthropic thinking block is missing its signature",
                    partial_output=True,
                )
            return ModelResponse(
                content=self._text(text_blocks),
                tool_calls=tuple(
                    ToolCall(
                        block["id"],
                        block["name"],
                        "".join(block["arg_parts"]),
                    )
                    for _, block in sorted(tool_blocks.items())
                ),
                finish_reason=finish_reason,
                usage=ModelUsage(
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cached_input_tokens=cached_input_tokens,
                ),
                provider_data={
                    **provider_data,
                    "thinking_blocks": tuple(
                        thinking_blocks[index]
                        for index in sorted(thinking_blocks)
                    ),
                }
                if thinking_blocks
                else provider_data,
            )
        except ProviderError:
            raise
        except (
            TimeoutError,
            httpx.HTTPError,
            json.JSONDecodeError,
            KeyError,
        ) as exc:
            raise ProviderError(
                f"Anthropic stream failed: {exc}",
                retryable=True,
                partial_output=bool(
                    text_blocks
                    or tool_blocks
                    or thinking_blocks
                    or thinking_parts
                    or provider_data
                ),
            ) from exc

    def _endpoint(self) -> str:
        if self.base_url.endswith("/v1/messages"):
            return self.base_url
        return self.base_url + "/v1/messages"

    @staticmethod
    def _text(blocks: Mapping[int, list[str]]) -> str:
        return "".join("".join(parts) for _, parts in sorted(blocks.items()))

    @staticmethod
    # bits:explain(BCS003): SSE state; split scatters state; keep protocol
    def _messages(messages: tuple[Message, ...]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for message in messages:
            # bits:allow(BCS007): Python has no brace blocks
            if message.role == "system":
                continue
            if message.role == "assistant":
                content: list[dict[str, Any]] = [
                    dict(block)
                    for block in message.provider_data.get(
                        "thinking_blocks", ()
                    )
                ]
                if message.content:
                    content.append({"type": "text", "text": message.content})
                content.extend(
                    {
                        "type": "tool_use",
                        "id": call.call_id,
                        "name": call.name,
                        "input": json.loads(call.arguments),
                    }
                    for call in message.tool_calls
                )
                projected = {"role": "assistant", "content": content}
                for key, value in message.provider_data.items():
                    if key not in ("thinking_blocks", "working_context"):
                        projected[key] = value
                result.append(projected)
            elif message.role == "tool":
                result.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": message.tool_call_id,
                                "content": message.content,
                                "is_error": message.content.startswith(
                                    "[tool error]"
                                ),
                            }
                        ],
                    }
                )
            else:
                result.append({"role": "user", "content": message.content})
        _mark_user_cache_breakpoints(result)
        return result

    @staticmethod
    def _finish_reason(value: Any) -> FinishReason | None:
        return {
            "end_turn": FinishReason.STOP,
            "stop_sequence": FinishReason.STOP,
            "tool_use": FinishReason.TOOL_CALLS,
            "max_tokens": FinishReason.LENGTH,
            "refusal": FinishReason.CONTENT_FILTER,
        }.get(value)


def _mark_user_cache_breakpoints(messages: list[dict[str, Any]]) -> None:
    user_indices = [
        index
        for index, message in enumerate(messages)
        if message["role"] == "user"
    ][-3:]
    for index in user_indices:
        content = messages[index]["content"]
        if isinstance(content, str):
            messages[index]["content"] = [
                {
                    "type": "text",
                    "text": content,
                    "cache_control": {"type": "ephemeral"},
                }
            ]
        elif isinstance(content, list) and content:
            content[-1]["cache_control"] = {"type": "ephemeral"}
