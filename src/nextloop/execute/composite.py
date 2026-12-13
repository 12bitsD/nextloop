from __future__ import annotations

import asyncio
import importlib
import re
from collections.abc import Mapping, Sequence
from typing import Any

import jsonschema

from ..contracts import (
    HarnessError,
    ToolCall,
    ToolConfig,
    ToolOutcome,
    ToolRuntime,
    ToolSpec,
    ValidatedCall,
    ValidationIssue,
)
from .cleanup import wait_for_cleanup
from .mcp import McpStdioRuntime
from .mcp_http import McpHttpRuntime
from .stdio import StdioDriver
from .tools import ToolRegistry, validate_calls

# bits:allow(BCS011): type alias, not mutable runtime state
ManagedRuntime = StdioDriver | McpStdioRuntime


class CompositeToolRuntime:
    def __init__(
        self,
        runtimes: Sequence[ToolRuntime] = (),
        *,
        stdio: Sequence[ManagedRuntime] = (),
        origins: Sequence[str] = (),
        stdio_origins: Sequence[str] = (),
    ) -> None:
        self._runtimes = tuple(runtimes)
        self._stdio = tuple(stdio)
        self._origins = tuple(origins) or tuple(
            "Python runtime" for _ in self._runtimes
        )
        self._stdio_origins = tuple(stdio_origins) or tuple(
            f"stdio worker {' '.join(driver.config.command)}"
            for driver in self._stdio
        )
        self._owners: dict[str, ToolRuntime] = {}
        self._specs: dict[str, ToolSpec] = {}
        self._stdio_specs: list[tuple[ToolSpec, ToolRuntime]] = []
        self._validated_ids: set[int] = set()
        self._started = False
        self._start_lock = asyncio.Lock()
        for runtime, origin in zip(self._runtimes, self._origins, strict=True):
            for spec in runtime.catalog():
                self._check_spec(spec, origin, self._specs)
        self._refresh_dynamic()

    @classmethod
    def from_configs(
        cls, configs: Sequence[ToolConfig], *, sensitive_env: Sequence[str] = ()
    ) -> CompositeToolRuntime:
        runtimes: list[ToolRuntime] = []
        origins: list[str] = []
        stdio: list[ManagedRuntime] = []
        stdio_origins: list[str] = []
        for config in configs:
            # bits:allow(BCS007): Python has no brace blocks
            if config.driver == "python":
                if config.target is None:
                    raise HarnessError("Python Tool requires target")
                runtimes.append(load_python_tools(config.target))
                origins.append(f"Python target {config.target}")
            elif config.driver == "stdio":
                stdio.append(StdioDriver(config, sensitive_env=sensitive_env))
                stdio_origins.append(f"stdio worker {' '.join(config.command)}")
            elif config.driver == "mcp":
                stdio.append(
                    McpStdioRuntime(config, sensitive_env=sensitive_env)
                )
                stdio_origins.append(f"MCP server {' '.join(config.command)}")
            elif config.driver == "mcp_http":
                stdio.append(McpHttpRuntime(config))
                stdio_origins.append(f"MCP HTTP server {config.url}")
            else:
                raise HarnessError(f"Unsupported Tool driver: {config.driver}")
        return cls(
            runtimes,
            stdio=stdio,
            origins=origins,
            stdio_origins=stdio_origins,
        )

    async def start(self) -> None:
        async with self._start_lock:
            if self._started:
                return
            for driver, origin in zip(
                self._stdio, self._stdio_origins, strict=True
            ):
                await driver.start()
                self._add_catalog(driver, origin)
            self._started = True

    async def start_eager(self, configs: Sequence[ToolConfig]) -> None:
        eager = [
            (driver, origin)
            for driver, config, origin in zip(
                self._stdio,
                _stdio_configs(configs),
                self._stdio_origins,
                strict=True,
            )
            if config.start == "eager"
        ]
        for driver, origin in eager:
            await driver.start()
            self._add_catalog(driver, origin)

    def catalog(self) -> Sequence[ToolSpec]:
        self._refresh_dynamic()
        return tuple(self._specs.values())

    def validate(
        self, calls: Sequence[ToolCall]
    ) -> tuple[tuple[ValidatedCall, ...], tuple[ValidationIssue, ...]]:
        self._refresh_dynamic()
        validated, issues = validate_calls(calls, self._specs)
        if not issues:
            return validated, issues
        by_id = {call.call_id: call for call in calls if call.call_id}
        rewritten: list[ValidationIssue] = []
        for issue in issues:
            replaced = issue
            call = by_id.get(issue.call_id)
            if issue.message == "Unknown Tool name" and call is not None:
                for runtime in self._runtimes:
                    policy = getattr(runtime, "policy_issue", None)
                    if callable(policy):
                        custom = policy(call)
                        if custom is not None:
                            replaced = custom
                            break
            rewritten.append(replaced)
        return (), tuple(rewritten)

    async def execute(
        self,
        call: ToolCall,
        arguments: Mapping[str, Any],
        *,
        session_id: str,
        turn: int,
        step: int,
        cancel: asyncio.Event,
    ) -> ToolOutcome:
        await self.start()
        self._refresh_dynamic()
        runtime = self._owners[call.name]
        return await runtime.execute(
            call,
            arguments,
            session_id=session_id,
            turn=turn,
            step=step,
            cancel=cancel,
        )

    async def close(self) -> None:
        cancelled = await wait_for_cleanup(asyncio.create_task(self._close()))
        if cancelled:
            raise asyncio.CancelledError()

    async def _close(self) -> None:
        for driver in self._stdio:
            await driver.close()

    def _add_catalog(
        self, runtime: ToolRuntime, origin: str = "Tool runtime"
    ) -> None:
        if any(owner is runtime for _, owner in self._stdio_specs):
            return
        for spec in runtime.catalog():
            self._check_spec(spec, origin, self._specs)
            self._stdio_specs.append((spec, runtime))
        self._refresh_dynamic()

    def _check_spec(
        self, spec: ToolSpec, origin: str, existing: Mapping[str, ToolSpec]
    ) -> None:
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", spec.name) is None:
            raise HarnessError(
                f"{origin}: Tool '{spec.name}' has invalid name; expected 1-64 characters "
                "matching [A-Za-z][A-Za-z0-9_-]*"
            )
        if id(spec) not in self._validated_ids:
            try:
                jsonschema.Draft202012Validator.check_schema(spec.parameters)
            except jsonschema.SchemaError as exc:
                raise HarnessError(
                    f"{origin}: Tool '{spec.name}' has invalid JSON Schema: {exc.message}"
                ) from exc
            self._validated_ids.add(id(spec))
        if spec.name in existing:
            raise HarnessError(f"{origin}: Duplicate Tool name: {spec.name}")

    def _refresh_dynamic(self) -> None:
        specs: dict[str, ToolSpec] = {}
        owners: dict[str, ToolRuntime] = {}
        for runtime, origin in zip(self._runtimes, self._origins, strict=True):
            for spec in runtime.catalog():
                if spec.name in specs:
                    raise HarnessError(
                        f"{origin}: Duplicate Tool name: {spec.name}"
                    )
                if id(spec) not in self._validated_ids:
                    self._check_spec(spec, origin, specs)
                specs[spec.name] = spec
                owners[spec.name] = runtime
        for spec, owner in self._stdio_specs:
            specs[spec.name] = spec
            owners[spec.name] = owner
        self._specs = specs
        self._owners = owners


def load_python_tools(target: str) -> ToolRegistry:
    module_name, separator, register_name = target.partition(":")
    if not separator or not module_name or not register_name:
        raise HarnessError(
            "Python Tool target must have the form module:register"
        )
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise HarnessError(
            f"Cannot import Python Tool module '{module_name}': {exc}"
        ) from exc
    register = getattr(module, register_name, None)
    if not callable(register):
        raise HarnessError(f"Python Tool target '{target}' is not callable")
    registry = ToolRegistry()
    try:
        register(registry)
    except Exception as exc:
        raise HarnessError(
            f"Python Tool registration '{target}' failed: {exc}"
        ) from exc
    if not registry.catalog():
        raise HarnessError(
            f"Python Tool registration '{target}' registered no Tools"
        )
    return registry


def _stdio_configs(configs: Sequence[ToolConfig]) -> tuple[ToolConfig, ...]:
    return tuple(
        config
        for config in configs
        if config.driver in ("stdio", "mcp", "mcp_http")
    )
