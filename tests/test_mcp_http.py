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


def test_tool_config_repr_hides_secret_headers() -> None:
    cfg = ToolConfig(
        driver="mcp_http",
        url="https://mcp.example.test/mcp",
        headers={"Authorization": "Bearer secret-token"},
    )
    assert "secret-token" not in repr(cfg)
    assert "headers=" not in repr(cfg)


async def test_mcp_http_image_permissions_are_owner_only(
    tmp_path: Path,
) -> None:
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
        saved = await asyncio.to_thread(lambda: list(tmp_path.glob("*.png")))
        assert len(saved) == 1
        mode = (await asyncio.to_thread(saved[0].stat)).st_mode
        assert mode & 0o777 == 0o600
    finally:
        await runtime.close()
        await client.aclose()


async def test_mcp_http_oversized_image_is_omitted_without_disk_write(
    tmp_path: Path,
) -> None:
    oversized = "A" * (23 * 1024 * 1024)

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        method = payload.get("method")
        if method == "notifications/initialized":
            return httpx.Response(202)
        rid = payload.get("id")
        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
            }
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "shot",
                        "description": "shot",
                        "inputSchema": {"type": "object"},
                    }
                ]
            }
        else:
            result = {
                "content": [
                    {
                        "type": "image",
                        "data": oversized,
                        "mimeType": "image/png",
                    }
                ]
            }
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": rid, "result": result}
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    runtime = McpHttpRuntime(_http_config(tmp_path), http_client=client)
    try:
        outcome = await runtime.execute(
            ToolCall(call_id="c1", name="demo__shot", arguments="{}"),
            {},
            session_id="s1",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(outcome, Completed)
        assert "exceeds 16MB limit" in outcome.content
        entries = await asyncio.to_thread(lambda: list(tmp_path.iterdir()))
        assert entries == []
    finally:
        await runtime.close()
        await client.aclose()


@pytest.mark.parametrize("failure_kind", ["404", "timeout", "500"])
async def test_mcp_http_reconnects_and_retries_after_transient_failure(
    failure_kind: str,
) -> None:
    seen: list[dict[str, Any]] = []
    state = {"calls": 0, "session": "sess-old"}

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        seen.append(
            {
                "method": payload.get("method"),
                "session": request.headers.get("mcp-session-id", ""),
            }
        )
        method = payload.get("method")
        if method in ("notifications/initialized", "notifications/cancelled"):
            return httpx.Response(202)
        rid = payload.get("id")
        if method == "initialize":
            resp = httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                    },
                },
                headers={"Mcp-Session-Id": state["session"]},
            )
            return resp
        if method == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "tools": [
                            {
                                "name": "echo",
                                "description": "echo",
                                "inputSchema": {"type": "object"},
                            }
                        ]
                    },
                },
            )
        state["calls"] += 1
        if state["calls"] == 1:
            if failure_kind == "timeout":
                raise httpx.ReadTimeout(
                    "transient network timeout", request=request
                )
            return httpx.Response(int(failure_kind))
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": "recovered"}]},
            },
        )

    def flip_session(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        if payload.get("method") == "initialize" and len(seen) > 3:
            state["session"] = "sess-new"
        return handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(flip_session))
    runtime = McpHttpRuntime(_http_config(), http_client=client)
    try:
        await runtime.start()
        outcome = await runtime.execute(
            ToolCall(call_id="c1", name="demo__echo", arguments="{}"),
            {},
            session_id="s1",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(outcome, Completed), outcome
        assert outcome.content == "recovered"
        reinit = [item for item in seen[3:] if item["method"] == "initialize"]
        assert reinit and reinit[0]["session"] == ""
        assert seen[-1]["method"] == "tools/call"
        assert seen[-1]["session"] == "sess-new"
        second = await runtime.execute(
            ToolCall(call_id="c2", name="demo__echo", arguments="{}"),
            {},
            session_id="s1",
            turn=1,
            step=2,
            cancel=asyncio.Event(),
        )
        assert isinstance(second, Completed) and second.content == "recovered"
    finally:
        await runtime.close()
        await client.aclose()


async def test_mcp_http_recovers_after_tool_call_timeout() -> None:
    state = {"slow_calls": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        method = payload.get("method")
        if method in ("notifications/initialized", "notifications/cancelled"):
            return httpx.Response(202)
        rid = payload.get("id")
        if method == "initialize":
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
                headers={"Mcp-Session-Id": f"sess-{state['slow_calls']}"},
            )
        if method == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "tools": [
                            {
                                "name": "slow",
                                "description": "slow",
                                "inputSchema": {"type": "object"},
                            }
                        ]
                    },
                },
            )
        state["slow_calls"] += 1
        if state["slow_calls"] == 1:
            await asyncio.sleep(0.2)
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": "ok-after"}]},
            },
        )

    cfg = ToolConfig(
        driver="mcp_http",
        url="https://mcp.example.test/mcp",
        namespace="demo",
        timeout_seconds=0.05,
        cancel_grace_seconds=0.01,
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    runtime = McpHttpRuntime(cfg, http_client=client)
    try:
        first = await runtime.execute(
            ToolCall(call_id="c1", name="demo__slow", arguments="{}"),
            {},
            session_id="s1",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert not isinstance(first, Completed)
        second = await runtime.execute(
            ToolCall(call_id="c2", name="demo__slow", arguments="{}"),
            {},
            session_id="s1",
            turn=1,
            step=2,
            cancel=asyncio.Event(),
        )
        assert isinstance(second, Completed), second
        assert second.content == "ok-after"
    finally:
        await runtime.close()
        await client.aclose()


async def test_mcp_http_marks_broken_only_when_reconnect_also_fails() -> None:
    state = {"inits": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        method = payload.get("method")
        if method == "initialize":
            state["inits"] += 1
            if state["inits"] > 1:
                return httpx.Response(500)
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": payload.get("id"),
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                    },
                },
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": payload.get("id"),
                    "result": {
                        "tools": [
                            {
                                "name": "echo",
                                "description": "echo",
                                "inputSchema": {"type": "object"},
                            }
                        ]
                    },
                },
            )
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    runtime = McpHttpRuntime(_http_config(), http_client=client)
    try:
        await runtime.start()
        assert not runtime._broken
        outcome = await runtime.execute(
            ToolCall(call_id="c1", name="demo__echo", arguments="{}"),
            {},
            session_id="s1",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert not isinstance(outcome, Completed)
        assert runtime._broken
        assert state["inits"] == 2
    finally:
        await runtime.close()
        await client.aclose()
