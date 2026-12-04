from __future__ import annotations

from nextloop import ToolRegistry, tool


@tool(mode="parallel")
def python_echo(text: str) -> str:
    """Return text through a Python Tool"""
    return text


def register(registry: ToolRegistry) -> None:
    registry.register(python_echo.spec, python_echo._nextloop_handler)
