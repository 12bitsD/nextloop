from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import os
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import jsonschema

from ..contracts import (
    API_VERSION,
    Completed,
    ToolCall,
    ToolConfig,
    ToolEffect,
    ToolExecutionMode,
    ToolOutcome,
    ToolSpec,
)
from .cleanup import wait_for_cleanup
from .stdio_transport import StdioProtocolError, StdioTransport

MCP_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_MCP_PROTOCOL_VERSIONS = frozenset(
    {"2024-11-05", "2025-03-26", MCP_PROTOCOL_VERSION}
)
_IMAGE_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
MCP_MAX_CATALOG_PAGES = 100
MCP_MAX_CATALOG_TOOLS = 1000
MCP_MAX_CATALOG_BYTES = 4 * 1024 * 1024
MCP_CATALOG_TIMEOUT_SECONDS = 30.0
MCP_MAX_IMAGE_BYTES = 16 * 1024 * 1024
_MAX_IMAGE_BASE64_CHARS = ((MCP_MAX_IMAGE_BYTES + 2) // 3) * 4 + 4


class McpStdioRuntime(StdioTransport):
    def __init__(
        self,
        config: ToolConfig,
        *,
        sensitive_env: Sequence[str] = (),
        artifact_dir: str | Path | None = None,
    ) -> None:
        if config.driver != "mcp" or not config.command:
            raise ValueError(
                "McpStdioRuntime requires an mcp ToolConfig with a command"
            )
        super().__init__(config, sensitive_env=sensitive_env)
        self._initialized = False
        self._artifact_dir = _resolve_artifact_dir(config, artifact_dir)

    def _protocol_version(self) -> str:
        return MCP_PROTOCOL_VERSION

    def _accept_protocol_version(self, response: Mapping[str, Any]) -> None:
        if response.get("protocolVersion") != self._protocol_version():
            raise StdioProtocolError(
                "MCP server returned an unsupported protocol version"
            )

    async def _shutdown(self) -> None:
        await self._terminate()

    async def start(self) -> None:
        async with self._start_lock:
            if self._initialized:
                return
            try:
                await self._spawn()
                response = await self._request(
                    "initialize",
                    {
                        "protocolVersion": self._protocol_version(),
                        "capabilities": {},
                        "clientInfo": {
                            "name": "nextloop",
                            "version": API_VERSION,
                        },
                    },
                    request_timeout=10.0,
                )
                self._accept_protocol_version(response)
                capabilities = response.get("capabilities")
                if not isinstance(capabilities, Mapping) or not isinstance(
                    capabilities.get("tools"), dict
                ):
                    raise StdioProtocolError(
                        "MCP server does not support Tools"
                    )
                await self._send(
                    {"jsonrpc": "2.0", "method": "notifications/initialized"}
                )
                self._specs = await self._load_catalog()
                self._initialized = True
            except BaseException:
                await wait_for_cleanup(asyncio.create_task(self._shutdown()))
                raise

    # bits:explain(BCS003): turn state machine; split risks order; preserve I/O
    async def _load_catalog(self) -> tuple[ToolSpec, ...]:
        deadline = time.monotonic() + MCP_CATALOG_TIMEOUT_SECONDS
        tools = []
        cursor: dict[str, Any] = {}
        seen_cursors: set[str] = set()
        catalog_bytes = 0
        for _ in range(MCP_MAX_CATALOG_PAGES):
            # bits:allow(BCS007): Python has no brace blocks
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise StdioProtocolError(
                    "MCP catalog initialization deadline exceeded"
                )
            listed = await self._request(
                "tools/list", cursor, request_timeout=min(10.0, remaining)
            )
            raw_tools = listed.get("tools")
            if not isinstance(raw_tools, list):
                raise StdioProtocolError(
                    "MCP tools/list result.tools must be an array"
                )
            catalog_bytes += len(
                json.dumps(raw_tools, ensure_ascii=False).encode("utf-8")
            )
            if catalog_bytes > MCP_MAX_CATALOG_BYTES:
                raise StdioProtocolError("MCP catalog byte limit exceeded")
            tools.extend(raw_tools)
            if len(tools) > MCP_MAX_CATALOG_TOOLS:
                raise StdioProtocolError(
                    "MCP catalog Tool count limit exceeded"
                )
            next_cursor = listed.get("nextCursor")
            if next_cursor is None:
                break
            if not isinstance(next_cursor, str) or next_cursor in seen_cursors:
                raise StdioProtocolError(
                    "MCP tools/list returned a repeated cursor"
                )
            seen_cursors.add(next_cursor)
            cursor = {"cursor": next_cursor}
        else:
            raise StdioProtocolError("MCP catalog page limit exceeded")
        specs = []
        remote_names: dict[str, str] = {}
        for item in tools:
            # bits:allow(BCS007): Python has no brace blocks
            if not isinstance(item, dict) or not isinstance(
                item.get("name"), str
            ):
                raise StdioProtocolError(
                    "MCP Tool specification must have a name"
                )
            remote_name = item["name"]
            parameters = item.get("inputSchema", {"type": "object"})
            if not isinstance(parameters, dict):
                raise StdioProtocolError(
                    f"MCP Tool {remote_name} inputSchema must be an object"
                )
            try:
                jsonschema.Draft202012Validator.check_schema(parameters)
            except jsonschema.SchemaError as exc:
                raise StdioProtocolError(
                    f"MCP Tool {remote_name} has invalid inputSchema: {exc.message}"
                ) from exc
            name = (
                f"{self.config.namespace}__{remote_name}"
                if self.config.namespace
                else remote_name
            )
            if name in remote_names:
                raise StdioProtocolError(f"Duplicate MCP Tool name: {name}")
            specs.append(
                ToolSpec(
                    name=name,
                    description=str(item.get("description", "")),
                    parameters=parameters,
                    mode=ToolExecutionMode.EXCLUSIVE,
                    resources=self.config.resources,
                    timeout_seconds=self.config.timeout_seconds,
                    effect=ToolEffect(
                        self.config.effect or ToolEffect.NON_IDEMPOTENT
                    ),
                )
            )
            remote_names[name] = remote_name
        self._remote_names = remote_names
        return tuple(specs)

    def _unknown_tool(self, call: ToolCall) -> ToolOutcome:
        return Completed(f"Unknown MCP Tool: {call.name}", is_error=True)

    def _call_params(
        self,
        remote_name: str,
        arguments: Mapping[str, Any],
        session_id: str,
        turn: int,
        step: int,
        *,
        operation_id: str | None,
        effect: ToolEffect,
    ) -> Mapping[str, Any]:
        return {
            "name": remote_name,
            "arguments": dict(arguments),
            "_meta": {
                "nextloop/operation_id": operation_id,
                "nextloop/effect": effect.value,
            },
        }

    def _response_outcome(
        self, response: Mapping[str, Any], call: ToolCall
    ) -> ToolOutcome:
        if "error" in response:
            return Completed(
                f"MCP tools/call error: {response['error']}", is_error=True
            )
        result = response.get("result")
        if not isinstance(result, dict):
            raise StdioProtocolError("MCP tools/call result must be an object")
        return self._outcome(result)

    async def _cancel_request(self, request_id: str, remote_name: str) -> None:
        await self._send(
            {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {
                    "requestId": request_id,
                    "reason": "nextloop cancelled",
                },
            },
            send_timeout=0.05,
        )

    async def _close(self) -> None:
        async with self._start_lock:
            self._closed = True
            process = self._process
            try:
                if process is not None and process.returncode is None:
                    if process.stdin is not None:
                        process.stdin.close()
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(process.wait(), timeout=0.25)
            finally:
                await self._terminate()

    def _outcome(self, response: Mapping[str, Any]) -> ToolOutcome:
        content = response.get("content", [])
        if not isinstance(content, list):
            return Completed(
                "MCP Tool result content must be an array", is_error=True
            )
        text: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                return Completed(
                    "Unsupported MCP Tool content block", is_error=True
                )
            kind = block.get("type")
            if kind == "text":
                if not isinstance(block.get("text"), str):
                    return Completed(
                        "Invalid MCP text content block", is_error=True
                    )
                text.append(block["text"])
            elif kind == "image":
                text.append(_render_image_block(block, self._artifact_dir))
            else:
                return Completed(
                    "Unsupported MCP Tool content block", is_error=True
                )
        return Completed(
            "".join(text),
            is_error=bool(response.get("isError", False)),
            structured=response.get("structuredContent"),
        )


def _resolve_artifact_dir(
    config: ToolConfig, override: str | Path | None
) -> Path | None:
    raw = override if override is not None else config.artifact_dir
    if raw is None or not str(raw).strip():
        return None
    return Path(raw).expanduser()


def _render_image_block(
    block: Mapping[str, Any], artifact_dir: Path | None
) -> str:
    mime = str(block.get("mimeType") or "application/octet-stream")
    placeholder = f"[image content omitted: mime={mime}]"
    data = block.get("data")
    if artifact_dir is None or not isinstance(data, str):
        return placeholder
    oversized = f"[image omitted: exceeds 16MB limit (mime={mime})]"
    if len(data) > _MAX_IMAGE_BASE64_CHARS:
        return oversized
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        return placeholder
    if len(raw) > MCP_MAX_IMAGE_BYTES:
        return oversized
    try:
        ext = _IMAGE_EXTENSIONS.get(mime.lower(), ".bin")
        artifact_dir.mkdir(parents=True, exist_ok=True)
        target = artifact_dir / f"mcp_{uuid.uuid4().hex[:12]}{ext}"
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fp:
            fp.write(raw)
        os.chmod(target, 0o600)
    except OSError:
        return placeholder
    return f"[image saved to {target}]"
