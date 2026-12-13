from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from nextloop import (
    Completed,
    CompositeToolRuntime,
    ToolCall,
    ToolConfig,
)
from nextloop.execute.mcp_http import McpHttpRuntime

PNG_1X1 = base64.b64encode(
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
).decode("ascii")


def _http_config(
    tmp_path: Path | None = None, *, eager: bool = False
) -> ToolConfig:
    return ToolConfig(
        driver="mcp_http",
        url="https://mcp.example.test/mcp",
        namespace="demo",
        headers={"Authorization": "Bearer test-token"},
        start="eager" if eager else "lazy",
        artifact_dir=str(tmp_path) if tmp_path is not None else None,
    )


def _fake_transport(
    seen: list[dict[str, Any]],
    *,
    mode: str = "json",
    with_image: bool = False,
) -> httpx.MockTransport:
    def _respond(payload: dict[str, Any], request_id: Any) -> httpx.Response:
        body = json.dumps({"jsonrpc": "2.0", "id": request_id, **payload})
        if mode == "sse":
            note = json.dumps(
                {"jsonrpc": "2.0", "method": "notifications/message"}
            )
            frame = (
                f"event: message\ndata: {note}\n\n"
                f": keepalive\n"
                f"event: message\ndata: {body}\n\n"
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=frame.encode("utf-8"),
            )
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=body.encode("utf-8"),
        )

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        seen.append(
            {
                "payload": payload,
                "headers": {k.lower(): v for k, v in request.headers.items()},
            }
        )
        method = payload.get("method")
        if method in ("notifications/initialized", "notifications/cancelled"):
            return httpx.Response(202)
        rid = payload.get("id")
        if method == "initialize":
            resp = _respond(
                {
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "fake-http", "version": "1"},
                    }
                },
                rid,
            )
            resp.headers["Mcp-Session-Id"] = "sess-abc-123"
            return resp
        if method == "tools/list":
            return _respond(
                {
                    "result": {
                        "tools": [
                            {
                                "name": "echo",
                                "description": "Echo text or image",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {"text": {"type": "string"}},
                                },
                            }
                        ]
                    }
                },
                rid,
            )
        if method == "tools/call":
            content: list[dict[str, Any]] = [
                {
                    "type": "text",
                    "text": "echo:"
                    + str(payload["params"]["arguments"].get("text", "")),
                }
            ]
            if with_image:
                content.append(
                    {"type": "image", "data": PNG_1X1, "mimeType": "image/png"}
                )
            return _respond({"result": {"content": content}}, rid)
        return httpx.Response(400)

    return httpx.MockTransport(handler)


@pytest.mark.parametrize("mode", ["json", "sse"])
async def test_mcp_http_json_and_sse_session_headers(
    mode: str,
) -> None:
    seen: list[dict[str, Any]] = []
    client = httpx.AsyncClient(transport=_fake_transport(seen, mode=mode))
    runtime = McpHttpRuntime(_http_config(), http_client=client)
    try:
        await runtime.start()
        specs = runtime.catalog()
        assert [s.name for s in specs] == ["demo__echo"]
        assert (
            seen[0]["headers"]["accept"]
            == "application/json, text/event-stream"
        )
        assert seen[0]["headers"]["mcp-protocol-version"] == "2025-03-26"
        assert seen[0]["headers"]["authorization"] == "Bearer test-token"
        assert seen[1]["payload"]["method"] == "notifications/initialized"
        assert seen[1]["headers"]["mcp-session-id"] == "sess-abc-123"
        assert seen[2]["headers"]["mcp-session-id"] == "sess-abc-123"

        outcome = await runtime.execute(
            ToolCall(
                call_id="c1", name="demo__echo", arguments='{"text":"hi"}'
            ),
            {"text": "hi"},
            session_id="s1",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(outcome, Completed)
        assert outcome.content == "echo:hi"
        assert seen[-1]["headers"]["mcp-session-id"] == "sess-abc-123"
    finally:
        await runtime.close()
        await client.aclose()


async def test_mcp_http_image_saved_to_artifact_dir(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []
    client = httpx.AsyncClient(transport=_fake_transport(seen, with_image=True))
    runtime = McpHttpRuntime(_http_config(tmp_path), http_client=client)
    try:
        outcome = await runtime.execute(
            ToolCall(call_id="c1", name="demo__echo", arguments="{}"),
            {},
            session_id="s1",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(outcome, Completed)
        assert "[image saved to " in outcome.content
        saved = await asyncio.to_thread(lambda: list(tmp_path.glob("*.png")))
        assert len(saved) == 1
        raw = await asyncio.to_thread(saved[0].read_bytes)
        assert base64.b64encode(raw).decode() == PNG_1X1
        assert str(saved[0]) in outcome.content
    finally:
        await runtime.close()
        await client.aclose()


async def test_mcp_http_image_placeholder_without_artifact_dir() -> None:
    seen: list[dict[str, Any]] = []
    client = httpx.AsyncClient(transport=_fake_transport(seen, with_image=True))
    runtime = McpHttpRuntime(_http_config(), http_client=client)
    try:
        outcome = await runtime.execute(
            ToolCall(call_id="c1", name="demo__echo", arguments="{}"),
            {},
            session_id="s1",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(outcome, Completed)
        assert "[image content omitted: mime=image/png]" in outcome.content
    finally:
        await runtime.close()
        await client.aclose()


async def test_composite_runtime_mcp_http_eager_and_cancel() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        seen.append(payload)
        if payload.get("method") == "notifications/initialized":
            return httpx.Response(202)
        if payload.get("method") == "notifications/cancelled":
            return httpx.Response(202)
        rid = payload.get("id")
        if payload.get("method") == "initialize":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                    },
                },
            )
        if payload.get("method") == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "tools": [
                            {
                                "name": "slow",
                                "description": "Slow",
                                "inputSchema": {"type": "object"},
                            }
                        ]
                    },
                },
            )
        return httpx.Response(500)

    runtime = McpHttpRuntime(
        _http_config(eager=True),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    composite = CompositeToolRuntime(stdio=[runtime])
    try:
        await composite.start_eager([_http_config(eager=True)])
        assert [s.name for s in composite.catalog()] == ["demo__slow"]
        cancel = asyncio.Event()
        cancel.set()
        outcome = await composite.execute(
            ToolCall(call_id="c1", name="demo__slow", arguments="{}"),
            {},
            session_id="s1",
            turn=1,
            step=1,
            cancel=cancel,
        )
        assert not isinstance(outcome, Completed)
    finally:
        await composite.close()
