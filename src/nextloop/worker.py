from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Mapping
from typing import Any, BinaryIO, TextIO

from .contracts import (
    STDIO_PROTOCOL_VERSION,
    Cancelled,
    Completed,
    Skipped,
    ToolCall,
    ToolOutcome,
    UncertainHanging,
    UncertainSettled,
)
from .execute.stdio_transport import MAX_FRAME_BYTES
from .execute.tools import ToolRegistry


def _catalog_payload(registry: ToolRegistry) -> list[dict[str, Any]]:
    tools = []
    for spec in registry.catalog():
        item: dict[str, Any] = {
            "name": spec.name,
            "description": spec.description,
            "parameters": dict(spec.parameters),
            "mode": spec.mode.value,
            "effect": spec.effect.value,
            "resources": list(spec.resources),
        }
        if spec.timeout_seconds is not None:
            item["timeout_seconds"] = spec.timeout_seconds
        tools.append(item)
    return tools


def _result_payload(outcome: ToolOutcome) -> dict[str, Any]:
    if isinstance(outcome, Completed):
        payload: dict[str, Any] = {
            "content": outcome.content,
            "is_error": outcome.is_error,
            "concludes_turn": outcome.concludes_turn,
        }
        if outcome.structured is not None:
            payload["structured"] = outcome.structured
        if outcome.assets:
            payload["assets"] = list(outcome.assets)
        if outcome.release_resources:
            payload["release_resources"] = list(outcome.release_resources)
        return payload
    if isinstance(outcome, Skipped):
        return {"content": f"[skipped]\n{outcome.reason}", "is_error": True}
    if isinstance(outcome, Cancelled):
        return {
            "content": outcome.partial_content or "cancelled",
            "is_error": True,
        }
    if isinstance(outcome, UncertainSettled):
        return {"content": outcome.content, "is_error": True}
    if isinstance(outcome, UncertainHanging):
        return {"content": outcome.content, "is_error": True}
    return {"content": str(outcome), "is_error": True}


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def _read_line(stream: BinaryIO) -> bytes:
    line = stream.readline(MAX_FRAME_BYTES + 2)
    if len(line) > MAX_FRAME_BYTES + 1:
        raise ValueError("stdio frame exceeds 16MiB limit")
    return line.rstrip(b"\r\n") if line != b"\n" else b""


def _write_frame(stream: TextIO, data: str) -> None:
    stream.write(data)
    stream.flush()


async def serve_stdio(
    registry: ToolRegistry,
    *,
    server_name: str = "nextloop-worker",
    stdin: BinaryIO | None = None,
    stdout: TextIO | None = None,
) -> None:
    source = stdin or sys.stdin.buffer
    output = stdout or sys.stdout
    loop = asyncio.get_running_loop()
    write_lock = asyncio.Lock()

    async def emit(message: Mapping[str, Any]) -> None:
        data = json.dumps(message, separators=(",", ":")) + "\n"
        async with write_lock:
            await loop.run_in_executor(None, _write_frame, output, data)

    active: dict[str, tuple[asyncio.Task[None], asyncio.Event]] = {}
    pending: set[asyncio.Task[None]] = set()
    shutdown = asyncio.Event()

    async def run_call(request_id: Any, params: Mapping[str, Any]) -> None:
        name = str(params.get("name", ""))
        arguments = params.get("arguments") or {}
        raw_ctx = params.get("context") or {}
        cancel = asyncio.Event()
        if not isinstance(arguments, dict):
            await emit(
                _error(request_id, -32602, "arguments must be an object")
            )
            return
        call = ToolCall(
            call_id=str(request_id),
            name=name,
            arguments=json.dumps(arguments),
            operation_id=raw_ctx.get("operation_id"),
        )
        _, issues = registry.validate([call])
        if issues:
            await emit(_error(request_id, -32602, issues[0].message))
            return
        task = asyncio.current_task()
        assert task is not None
        active[name] = (task, cancel)
        try:
            outcome = await registry.execute(
                call,
                arguments,
                session_id=str(raw_ctx.get("session_id", "worker")),
                turn=int(raw_ctx.get("turn", 1)),
                step=int(raw_ctx.get("step", 1)),
                cancel=cancel,
            )
            await emit(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": _result_payload(outcome),
                }
            )
        except asyncio.CancelledError:
            await emit(_error(request_id, -32800, f"Tool {name} cancelled"))
        except Exception as exc:
            await emit(_error(request_id, -32000, str(exc)))
        finally:
            active.pop(name, None)

    async def dispatch(request: Mapping[str, Any]) -> None:
        method = request.get("method")
        request_id = request.get("id")
        if method == "notifications/cancelled":
            params = request.get("params") or {}
            target = active.get(str(params.get("name", "")))
            if target is not None:
                target[1].set()
                target[0].cancel()
            return
        if method == "tools/call":
            await run_call(request_id, request.get("params") or {})
            return
        if method == "ping":
            result: dict[str, Any] = {}
        elif method == "initialize":
            result = {
                "protocolVersion": STDIO_PROTOCOL_VERSION,
                "serverInfo": {"name": server_name},
            }
        elif method == "tools/list":
            result = {"tools": _catalog_payload(registry)}
        elif method == "shutdown":
            result = {}
        else:
            await emit(_error(request_id, -32601, f"Unknown method: {method}"))
            return
        await emit({"jsonrpc": "2.0", "id": request_id, "result": result})
        if method == "shutdown":
            shutdown.set()

    while not shutdown.is_set():
        try:
            line = await loop.run_in_executor(None, _read_line, source)
            if not line:
                break
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("request must be an object")
        except (ValueError, OSError) as exc:
            await emit(_error(None, -32700, str(exc)))
            break
        if request.get("method") == "tools/call":
            task = asyncio.create_task(dispatch(request))
            pending.add(task)
            task.add_done_callback(pending.discard)
        else:
            await dispatch(request)
    for task in pending:
        if not task.done():
            task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
