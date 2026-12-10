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


class OpenAIResponsesProvider(SSEProvider):
    """OpenAI Responses API (`POST /responses`) streaming provider.

    Use this provider for models exposed only through the Responses API rather
    than `/chat/completions`.
    """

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
        if "input" in parameters:
            raise ProviderError(
                "parameter 'input' is reserved and managed by nextloop"
            )
        body: dict[str, Any] = {
            **parameters,
            "model": self.model_id,
            "input": self._input_items(request.messages),
            "stream": True,
        }
        if request.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": dict(tool.parameters),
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
        reasoning_parts: list[str] = []
        calls: dict[str, dict[str, Any]] = {}
        index_map: dict[int, str] = {}
        finish_reason: FinishReason | None = None
        usage: ModelUsage | None = None
        done = False

        def has_partial() -> bool:
            return bool(
                content_parts or refusal_parts or calls or reasoning_parts
            )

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
                    if cancel.is_set():
                        return ModelResponse(
                            content="".join(content_parts),
                            refusal="".join(refusal_parts) or None,
                            tool_calls=self._tool_calls(calls),
                            finish_reason=FinishReason.CANCELLED,
                        )
                    if event in ("error", "response.failed"):
                        raise ProviderError(
                            f"OpenAI Responses stream error: {data}",
                            retryable=not has_partial(),
                            partial_output=has_partial(),
                        )
                    if data == "[DONE]":
                        break
                    if not event.startswith("response."):
                        continue
                    payload = json.loads(data)
                    if not isinstance(payload, Mapping):
                        raise ValueError(
                            f"unexpected Responses event payload: {type(payload).__name__}"
                        )
                    usage = self._usage_from_event(payload) or usage
                    if event == "response.output_item.added":
                        item = payload.get("item")
                        if (
                            isinstance(item, Mapping)
                            and item.get("type") == "function_call"
                        ):
                            call = self._ensure_call(
                                calls,
                                index_map,
                                self._output_index(payload),
                                item,
                            )
                            if emit is not None and call["name"]:
                                emit(
                                    {
                                        "channel": "tool_call",
                                        "index": call["index"],
                                        "call_id": call["id"],
                                        "name_delta": call["name"],
                                    }
                                )
                    elif event == "response.output_text.delta":
                        text = str(payload.get("delta") or "")
                        if text:
                            content_parts.append(text)
                            if emit is not None:
                                emit({"channel": "content", "delta": text})
                    elif event == "response.refusal.delta":
                        text = str(payload.get("delta") or "")
                        if text:
                            refusal_parts.append(text)
                            if emit is not None:
                                emit({"channel": "refusal", "delta": text})
                    elif event == "response.function_call_arguments.delta":
                        call = self._ensure_call(
                            calls,
                            index_map,
                            self._output_index(payload),
                            payload,
                        )
                        text = str(payload.get("delta") or "")
                        if text:
                            call["arg_parts"].append(text)
                        if emit is not None:
                            preview: dict[str, Any] = {
                                "channel": "tool_call",
                                "index": call["index"],
                                "call_id": call["id"],
                            }
                            if text:
                                preview["arguments_delta"] = text
                            emit(preview)
                    elif event == "response.function_call_arguments.done":
                        call = self._ensure_call(
                            calls,
                            index_map,
                            self._output_index(payload),
                            payload,
                        )
                        if "arguments" in payload:
                            call["args_done"] = str(payload["arguments"] or "")
                    elif event in (
                        "response.reasoning_summary_text.delta",
                        "response.reasoning_text.delta",
                    ):
                        text = str(payload.get("delta") or "")
                        if text:
                            reasoning_parts.append(text)
                            if emit is not None:
                                emit({"channel": "reasoning", "delta": text})
                    elif event in ("response.completed", "response.incomplete"):
                        done = True
                        final = payload.get("response") or {}
                        self._reconcile_output(
                            final.get("output") or [],
                            content_parts,
                            refusal_parts,
                            reasoning_parts,
                            calls,
                        )
                        if event == "response.incomplete":
                            details = final.get("incomplete_details") or {}
                            finish_reason = (
                                FinishReason.CONTENT_FILTER
                                if details.get("reason") == "content_filter"
                                else FinishReason.LENGTH
                            )
                        else:
                            finish_reason = (
                                FinishReason.TOOL_CALLS
                                if calls
                                else FinishReason.STOP
                            )
            if not done or finish_reason is None:
                raise ProviderError(
                    "OpenAI Responses stream ended before a terminal event",
                    retryable=not has_partial(),
                    partial_output=has_partial(),
                )
            provider_data: dict[str, Any] = {}
            if reasoning_parts:
                provider_data["reasoning_summary"] = "".join(reasoning_parts)
            return ModelResponse(
                content="".join(content_parts),
                refusal="".join(refusal_parts) or None,
                tool_calls=self._tool_calls(calls),
                finish_reason=finish_reason,
                usage=usage,
                provider_data=provider_data,
            )
        except ProviderError:
            raise
        except (
            TimeoutError,
            httpx.HTTPError,
            json.JSONDecodeError,
            TypeError,
            ValueError,
        ) as exc:
            raise ProviderError(
                f"OpenAI Responses stream failed: {exc}",
                retryable=not has_partial(),
                partial_output=has_partial(),
            ) from exc

    def _endpoint(self) -> str:
        if self.base_url.endswith("/responses"):
            return self.base_url
        return self.base_url + "/responses"

    @staticmethod
    def _input_items(messages: tuple[Message, ...]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for message in messages:
            if message.role == "tool":
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": message.tool_call_id,
                        "output": message.content,
                    }
                )
                continue
            if message.role == "assistant":
                if message.content:
                    items.append(
                        {
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": message.content,
                                }
                            ],
                        }
                    )
                for call in message.tool_calls:
                    items.append(
                        {
                            "type": "function_call",
                            "call_id": call.call_id,
                            "name": call.name,
                            "arguments": call.arguments,
                        }
                    )
                continue
            items.append(
                {
                    "role": message.role,
                    "content": [
                        {"type": "input_text", "text": message.content}
                    ],
                }
            )
        return items

    @staticmethod
    def _output_index(payload: Mapping[str, Any]) -> int | None:
        raw = payload.get("output_index")
        return None if raw is None else int(raw)

    @staticmethod
    def _tool_calls(calls: dict[str, dict[str, Any]]) -> tuple[ToolCall, ...]:
        return tuple(
            ToolCall(
                call["id"],
                call["name"],
                call["args_done"]
                if call["args_done"] is not None
                else "".join(call["arg_parts"]),
            )
            for call in sorted(calls.values(), key=lambda item: item["index"])
        )

    @staticmethod
    def _ensure_call(
        calls: dict[str, dict[str, Any]],
        index_map: dict[int, str],
        output_index: int | None,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        call_id = payload.get("call_id")
        item_id = payload.get("item_id") or payload.get("id")
        mapped = (
            index_map.get(output_index) if output_index is not None else None
        )
        if mapped is not None and mapped in calls:
            found = calls[mapped]
            if call_id:
                found["id"] = str(call_id)
            if item_id and not found["item_id"]:
                found["item_id"] = str(item_id)
            if payload.get("name") and not found["name"]:
                found["name"] = str(payload["name"])
            return found
        for key, existing in calls.items():
            if (call_id and existing["id"] == str(call_id)) or (
                item_id and existing["item_id"] == str(item_id)
            ):
                if output_index is not None:
                    index_map[output_index] = key
                if call_id:
                    existing["id"] = str(call_id)
                if payload.get("name") and not existing["name"]:
                    existing["name"] = str(payload["name"])
                return existing
        key = (
            f"call:{call_id}"
            if call_id
            else (f"item:{item_id}" if item_id else f"idx:{output_index}")
        )
        current = calls.get(key)
        if current is None:
            current = {
                "index": len(calls),
                "id": str(call_id or f"call_{len(calls)}"),
                "item_id": str(item_id) if item_id else None,
                "name": "",
                "arg_parts": [],
                "args_done": None,
            }
            calls[key] = current
        if output_index is not None:
            index_map[output_index] = key
        if call_id:
            current["id"] = str(call_id)
        if payload.get("name") and not current["name"]:
            current["name"] = str(payload["name"])
        return current

    @classmethod
    def _reconcile_output(
        cls,
        output: list[Any],
        content_parts: list[str],
        refusal_parts: list[str],
        reasoning_parts: list[str],
        calls: dict[str, dict[str, Any]],
    ) -> None:
        streamed_content = bool(content_parts)
        streamed_refusal = bool(refusal_parts)
        for item in output:
            if not isinstance(item, Mapping):
                continue
            item_type = item.get("type")
            if item_type == "message":
                for part in item.get("content") or []:
                    if not isinstance(part, Mapping):
                        continue
                    if (
                        part.get("type") == "output_text"
                        and not streamed_content
                    ):
                        text = str(part.get("text") or "")
                        if text:
                            content_parts.append(text)
                    elif part.get("type") == "refusal" and not streamed_refusal:
                        text = str(part.get("refusal") or "")
                        if text:
                            refusal_parts.append(text)
            elif item_type == "function_call":
                call = cls._ensure_call(calls, {}, None, item)
                if call["args_done"] is None and not call["arg_parts"]:
                    call["args_done"] = str(item.get("arguments") or "")
            elif item_type == "reasoning" and not reasoning_parts:
                for part in item.get("summary") or []:
                    if isinstance(part, Mapping) and part.get("text"):
                        reasoning_parts.append(str(part["text"]))

    @staticmethod
    def _usage_from_event(payload: Mapping[str, Any]) -> ModelUsage | None:
        response = payload.get("response")
        usage = response.get("usage") if isinstance(response, Mapping) else None
        if not isinstance(usage, Mapping):
            return None
        details = usage.get("input_tokens_details") or {}
        return ModelUsage(
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            cached_input_tokens=details.get("cached_tokens"),
        )
