from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx

from ..contracts import API_VERSION, ToolConfig
from .mcp import (
    SUPPORTED_MCP_PROTOCOL_VERSIONS,
    McpStdioRuntime,
    _resolve_artifact_dir,
)
from .stdio_transport import StdioProtocolError, StdioTransport

HTTP_MCP_PROTOCOL_VERSION = "2025-03-26"
MCP_ACCEPT_HEADER = "application/json, text/event-stream"


def _decode_json_rpc(raw: str) -> dict[str, Any] | None:
    try:
        message = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StdioProtocolError(
            "MCP HTTP server returned invalid JSON"
        ) from exc
    if not isinstance(message, dict):
        raise StdioProtocolError("MCP HTTP JSON-RPC message must be an object")
    return message


def _match_sse_frame(
    data_lines: list[str], request_id: str
) -> dict[str, Any] | None:
    if not data_lines:
        return None
    message = _decode_json_rpc("\n".join(data_lines))
    if (
        message is not None
        and "id" in message
        and str(message["id"]) == request_id
    ):
        return message
    return None


def _sse_response(text: str, request_id: str) -> dict[str, Any]:
    """Return the JSON-RPC response matching request_id from an SSE body."""
    data_lines: list[str] = []
    for line in (*text.splitlines(), ""):
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
            continue
        if line == "":
            matched = _match_sse_frame(data_lines, request_id)
            data_lines = []
            if matched is not None:
                return matched
    raise StdioProtocolError(
        "MCP HTTP SSE stream ended without a matching response id"
    )


def decode_http_response(
    response: httpx.Response, request_id: str
) -> dict[str, Any]:
    """Decode either a plain JSON or SSE-framed JSON-RPC HTTP response."""
    content_type = response.headers.get("content-type", "").lower()
    if "text/event-stream" in content_type:
        return _sse_response(response.text, request_id)
    message = _decode_json_rpc(response.text)
    assert message is not None
    return message


class _McpHttpStatusError(StdioProtocolError):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"MCP HTTP server returned status {status_code}")
        self.status_code = status_code


def _is_recoverable_http_error(exc: Exception) -> bool:
    if isinstance(exc, ConnectionError):
        return True
    return isinstance(exc, _McpHttpStatusError) and (
        exc.status_code == 404 or exc.status_code >= 500
    )


class McpHttpRuntime(McpStdioRuntime):
    """Streamable HTTP MCP client sharing the stdio MCP protocol codec."""

    def __init__(
        self,
        config: ToolConfig,
        *,
        artifact_dir: str | Path | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if config.driver not in ("mcp_http", "mcp") or not config.url:
            raise ValueError(
                "McpHttpRuntime requires an mcp_http ToolConfig with a url"
            )
        StdioTransport.__init__(self, config)
        self._initialized = False
        self._artifact_dir = _resolve_artifact_dir(config, artifact_dir)
        self._url = config.url.strip()
        self._custom_headers = dict(config.headers)
        self._session_id: str | None = None
        self._negotiated_version = HTTP_MCP_PROTOCOL_VERSION
        self._http = http_client
        self._owns_http = http_client is None
        self._http_timeout = config.timeout_seconds or 30.0
        self._reconnecting = False

    def _protocol_version(self) -> str:
        return self._negotiated_version

    def _accept_protocol_version(self, response: Mapping[str, Any]) -> None:
        version = response.get("protocolVersion")
        if not isinstance(version, str) or (
            version not in SUPPORTED_MCP_PROTOCOL_VERSIONS
        ):
            raise StdioProtocolError(
                "MCP server returned an unsupported protocol version"
            )
        self._negotiated_version = version

    def _transport_ready(self) -> bool:
        return not self._broken and not self._closed and self._http is not None

    async def _spawn(self) -> None:
        if self._closed:
            raise StdioProtocolError("MCP HTTP runtime is closed")
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=self._http_timeout)

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": MCP_ACCEPT_HEADER,
            "MCP-Protocol-Version": self._negotiated_version,
            **self._custom_headers,
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    async def _post(
        self, message: Mapping[str, Any], max_seconds: float
    ) -> httpx.Response:
        if self._http is None:
            raise ConnectionError("MCP HTTP client is not connected")
        try:
            response = await self._http.post(
                self._url,
                json=dict(message),
                headers=self._headers(),
                timeout=max_seconds,
            )
        except httpx.HTTPError as exc:
            raise ConnectionError(f"MCP HTTP request failed: {exc}") from exc
        session_id = response.headers.get("Mcp-Session-Id")
        if session_id:
            self._session_id = session_id
        if response.status_code >= 400:
            raise _McpHttpStatusError(response.status_code)
        return response

    async def _request_message(
        self,
        method: str,
        params: Mapping[str, Any],
        request_timeout: float | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        resolved_id = (
            request_id if request_id is not None else self._reserve_request_id()
        )
        payload = {
            "jsonrpc": "2.0",
            "id": resolved_id,
            "method": method,
            "params": dict(params),
        }
        timeout = request_timeout or self._http_timeout
        try:
            response = await self._post(payload, timeout)
        except (ConnectionError, _McpHttpStatusError) as exc:
            if (
                method == "initialize"
                or self._reconnecting
                or not _is_recoverable_http_error(exc)
            ):
                raise
            await self._reconnect()
            response = await self._post(payload, timeout)
        if response.status_code == 204 or not response.content:
            raise StdioProtocolError("MCP HTTP response body is empty")
        return decode_http_response(response, resolved_id)

    async def _send(
        self, message: Mapping[str, Any], send_timeout: float = 1.0
    ) -> None:
        await self._post(message, max(send_timeout, 1.0))

    async def _handshake(self) -> None:
        await self._shutdown()
        await self._spawn()
        response = await self._request(
            "initialize",
            {
                "protocolVersion": self._protocol_version(),
                "capabilities": {},
                "clientInfo": {"name": "nextloop", "version": API_VERSION},
            },
            request_timeout=10.0,
        )
        self._accept_protocol_version(response)
        capabilities = response.get("capabilities")
        if not isinstance(capabilities, Mapping) or not isinstance(
            capabilities.get("tools"), dict
        ):
            raise StdioProtocolError("MCP server does not support Tools")
        await self._send(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        self._specs = await self._load_catalog()
        self._initialized = True

    async def _reconnect(self) -> None:
        self._reconnecting = True
        self._session_id = None
        self._initialized = False
        try:
            await self._handshake()
        except Exception:
            self._broken = True
            await self._shutdown()
            raise
        finally:
            self._reconnecting = False

    async def _teardown_after_cancel(self) -> None:
        self._session_id = None
        self._initialized = False
        await self._shutdown()

    async def _shutdown(self) -> None:
        if self._owns_http and self._http is not None:
            await self._http.aclose()
            self._http = None

    async def _close(self) -> None:
        async with self._start_lock:
            self._closed = True
            await self._shutdown()
