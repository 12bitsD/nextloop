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


class OpenAIProvider(SSEProvider):
    # bits:explain(BCS003): SSE state; split scatters state; keep protocol
    async def _complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> ModelResponse:
        parameters = build_wire_parameters(
            self.default_parameters, request.parameters
        )
        body = {
            **parameters,
            "model": self.model_id,
            "messages": [
                self._message(message) for message in request.messages
            ],
            "stream": True,
        }
        if "stream_options" not in body:
            body["stream_options"] = {"include_usage": True}
        if request.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": dict(tool.parameters),
                    },
                }
                for tool in request.tools
            ]
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        client = await self._clients.client()
        content_parts: list[str] = []
        refusal_parts: list[str] = []
        calls: dict[int, dict[str, Any]] = {}
        reasoning_parts: dict[str, list[str]] = {}
        finish_reason: FinishReason | None = None
        usage: ModelUsage | None = None
        done = False
        provider_data: dict[str, Any] = {}
        try:
            async with client.stream(
                "POST",
                self._endpoint(),
                json=body,
                headers=headers,
            ) as response:
                if response.status_code >= 400:
                    error_text = await read_error_text(response)
                    raise ProviderError(
                        f"OpenAI HTTP {response.status_code}: {error_text}",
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
                            content="".join(content_parts),
                            finish_reason=FinishReason.CANCELLED,
                        )
                    if event == "error":
                        raise ProviderError(
                            f"OpenAI stream error: {data}",
                            partial_output=bool(
                                content_parts
                                or refusal_parts
                                or calls
                                or provider_data
                                or reasoning_parts
                            ),
                        )
                    if data == "[DONE]":
                        done = True
                        break
                    chunk = json.loads(data)
                    usage = self._usage(chunk.get("usage")) or usage
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    choice = choices[0]
                    delta = choice.get("delta") or {}
                    for key, value in delta.items():
                        private_field = key.startswith("reasoning") or key in (
                            "signature",
                            "encrypted_content",
                            "encrypted_reasoning",
                            "continuation_token",
                            "continuation_tokens",
                        )
                        if not private_field or value is None:
                            continue
                        if key in ("reasoning_content", "reasoning_summary"):
                            reasoning_parts.setdefault(key, []).append(
                                str(value)
                            )
                            if emit is not None:
                                emit(
                                    {
                                        "channel": "reasoning",
                                        "delta": str(value),
                                    }
                                )
                        else:
                            provider_data[key] = value
                    if delta.get("content"):
                        text = str(delta["content"])
                        content_parts.append(text)
                        if emit is not None:
                            emit({"channel": "content", "delta": text})
                    if delta.get("refusal"):
                        text = str(delta["refusal"])
                        refusal_parts.append(text)
                        if emit is not None:
                            emit({"channel": "refusal", "delta": text})
                    for fragment in delta.get("tool_calls") or []:
                        # bits:allow(BCS007): Python has no brace blocks
                        index = int(fragment["index"])
                        current = calls.setdefault(
                            index,
                            {
                                "id": f"call_{index}",
                                "name_parts": [],
                                "arg_parts": [],
                            },
                        )
                        function = fragment.get("function") or {}
                        call_id = fragment.get("id")
                        if call_id:
                            current["id"] = str(call_id)
                        name_delta = function.get("name")
                        if name_delta:
                            current["name_parts"].append(str(name_delta))
                        arguments_delta = function.get("arguments")
                        if arguments_delta:
                            current["arg_parts"].append(str(arguments_delta))
                        if emit is not None:
                            preview: dict[str, Any] = {
                                "channel": "tool_call",
                                "index": index,
                            }
                            if call_id:
                                preview["call_id"] = current["id"]
                            if name_delta:
                                preview["name_delta"] = str(name_delta)
                            if arguments_delta:
                                preview["arguments_delta"] = str(
                                    arguments_delta
                                )
                            emit(preview)
                    raw_finish_reason = choice.get("finish_reason")
                    if raw_finish_reason is not None:
                        mapped = self._finish_reason(raw_finish_reason)
                        if mapped is None:
                            raise ProviderError(
                                "OpenAI stream returned unknown finish reason: "
                                f"{raw_finish_reason}",
                                partial_output=bool(
                                    content_parts
                                    or refusal_parts
                                    or calls
                                    or provider_data
                                ),
                            )
                        finish_reason = mapped
            if not done:
                raise ProviderError(
                    "OpenAI stream ended before [DONE]",
                    retryable=True,
                    partial_output=bool(
                        content_parts
                        or refusal_parts
                        or calls
                        or provider_data
                        or reasoning_parts
                    ),
                )
            if finish_reason is None:
                raise ProviderError(
                    "OpenAI stream completed without a finish reason",
                    partial_output=bool(
                        content_parts
                        or refusal_parts
                        or calls
                        or provider_data
                        or reasoning_parts
                    ),
                )
            for key, parts in reasoning_parts.items():
                provider_data[key] = "".join(parts)
            return ModelResponse(
                content="".join(content_parts),
                refusal="".join(refusal_parts) or None,
                tool_calls=tuple(
                    ToolCall(
                        call["id"],
                        "".join(call["name_parts"]),
                        "".join(call["arg_parts"]),
                    )
                    for _, call in sorted(calls.items())
                ),
                finish_reason=finish_reason,
                usage=usage,
                provider_data=provider_data,
            )
        except ProviderError:
            raise
        except (TimeoutError, httpx.HTTPError, json.JSONDecodeError) as exc:
            partial = bool(
                content_parts
                or refusal_parts
                or calls
                or provider_data
                or reasoning_parts
            )
            raise ProviderError(
                f"OpenAI stream failed: {exc}",
                retryable=True,
                partial_output=partial,
            ) from exc

    def _endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return self.base_url + "/chat/completions"

    @staticmethod
    def _message(message: Message) -> dict[str, Any]:
        if message.role == "tool":
            return {
                "role": "tool",
                "tool_call_id": message.tool_call_id,
                "content": message.content,
            }
        value: dict[str, Any] = {
            "role": message.role,
            "content": message.content or None,
        }
        if message.tool_calls:
            value["tool_calls"] = [
                {
                    "id": call.call_id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": call.arguments,
                    },
                }
                for call in message.tool_calls
            ]
        if message.role == "assistant":
            value.update(
                {
                    key: item
                    for key, item in message.provider_data.items()
                    if key != "working_context"
                }
            )
        return value

    @staticmethod
    def _finish_reason(value: Any) -> FinishReason | None:
        return {
            "stop": FinishReason.STOP,
            "tool_calls": FinishReason.TOOL_CALLS,
            "length": FinishReason.LENGTH,
            "content_filter": FinishReason.CONTENT_FILTER,
        }.get(value)

    @staticmethod
    def _usage(value: Any) -> ModelUsage | None:
        if not isinstance(value, Mapping):
            return None
        details = value.get("prompt_tokens_details") or {}
        return ModelUsage(
            input_tokens=value.get("prompt_tokens"),
            output_tokens=value.get("completion_tokens"),
            cached_input_tokens=details.get("cached_tokens"),
        )
