from __future__ import annotations

import asyncio
import os

from nextloop import Completed, ToolContext, ToolRegistry
from nextloop.worker import serve_stdio

registry = ToolRegistry()


@registry.tool(mode="parallel")
def echo(text: str) -> Completed:
    """Return the supplied text"""
    return Completed(text, structured={"echo": text})


@registry.tool(
    resources=("python-wait",),
    timeout_seconds=5,
    additional_properties=True,
)
async def wait(seconds: float) -> str:
    """Wait for a number of seconds"""
    await asyncio.sleep(seconds)
    return "done"


@registry.tool()
def asset(path: str) -> Completed:
    """Return an existing asset by reference without reading it"""
    return Completed("Asset available", assets=(path,))


@registry.tool(effect="idempotent")
def context(ctx: ToolContext) -> Completed:
    """Return the operation context"""
    return Completed(
        "context",
        structured={
            "session_id": ctx.session_id,
            "turn": ctx.turn,
            "step": ctx.step,
            "operation_id": ctx.operation_id,
            "effect": "idempotent",
        },
    )


@registry.tool(resources=("python-crash",))
def crash() -> str:
    """Exit without settling the call"""
    os._exit(17)


if __name__ == "__main__":
    asyncio.run(serve_stdio(registry, server_name="python-worker"))
