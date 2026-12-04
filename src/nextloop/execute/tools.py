from __future__ import annotations

import asyncio
import inspect
import json
import re
import types
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import (
    Annotated,
    Any,
    Literal,
    Protocol,
    Union,
    cast,
    get_args,
    get_origin,
    get_type_hints,
)

import jsonschema

from ..contracts import (
    ApprovalPolicy,
    Cancelled,
    Completed,
    ToolCall,
    ToolEffect,
    ToolExecutionMode,
    ToolOutcome,
    ToolResultMode,
    ToolSpec,
    UncertainHanging,
    ValidatedCall,
    ValidationIssue,
)
from .cancellation import await_with_cancel


@dataclass(frozen=True)
class ToolContext:
    session_id: str
    turn: int
    step: int
    cancel: asyncio.Event
    operation_id: str | None = None


ToolHandler = Callable[[Mapping[str, Any], ToolContext], Any]

_TOOL_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")


class DecoratedTool(Protocol):
    spec: ToolSpec
    _nextloop_handler: ToolHandler

    def __call__(self, *args: Any, **kwargs: Any) -> Any: ...


def _is_context_type(annotation: Any) -> bool:
    if annotation is ToolContext:
        return True
    return ToolContext in get_args(annotation)


def _annotation_schema(annotation: Any) -> dict[str, Any]:
    if annotation is inspect.Parameter.empty or annotation is Any:
        return {}
    origin = get_origin(annotation)
    if origin is Annotated:
        base, *metadata = get_args(annotation)
        schema = _annotation_schema(base)
        for item in metadata:
            if isinstance(item, str) and item.strip():
                schema["description"] = item
                break
        return schema
    if origin in (Union, types.UnionType):
        args = [a for a in get_args(annotation) if a is not type(None)]
        if len(args) == 1:
            return _annotation_schema(args[0])
        if args:
            return {"anyOf": [_annotation_schema(a) for a in args]}
        return {}
    if origin is Literal:
        values = list(get_args(annotation))
        schema = {"enum": values}
        if values and all(isinstance(v, str) for v in values):
            schema["type"] = "string"
        return schema
    if annotation is str:
        return {"type": "string"}
    if annotation is bool:
        return {"type": "boolean"}
    if annotation is int:
        return {"type": "integer"}
    if annotation is float:
        return {"type": "number"}
    if origin in (list, Sequence) or annotation is list:
        item_args = get_args(annotation)
        return {
            "type": "array",
            "items": _annotation_schema(item_args[0]) if item_args else {},
        }
    if origin is dict or annotation is dict:
        return {"type": "object"}
    model_schema = getattr(annotation, "model_json_schema", None)
    if callable(model_schema):
        return cast("dict[str, Any]", model_schema())
    return {"type": "object"}


def tool(
    fn: Callable[..., Any] | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    mode: ToolExecutionMode | str = ToolExecutionMode.EXCLUSIVE,
    effect: ToolEffect | str = ToolEffect.NON_IDEMPOTENT,
    resources: Sequence[str] = (),
    timeout_seconds: float | None = None,
    result_mode: ToolResultMode | str = ToolResultMode.PREVIEW,
    approval: ApprovalPolicy | None = None,
    additional_properties: bool = False,
) -> Any:
    def decorate(target: Callable[..., Any]) -> DecoratedTool:
        tool_name = name or target.__name__
        if _TOOL_NAME_RE.fullmatch(tool_name) is None:
            raise ValueError(f"Invalid Tool name: {tool_name}")
        doc = inspect.getdoc(target) or ""
        summary = description or doc.strip().split("\n\n", 1)[0].replace(
            "\n", " "
        )
        signature = inspect.signature(target)
        hints = get_type_hints(target, include_extras=True)
        properties: dict[str, Any] = {}
        required: list[str] = []
        context_param: str | None = None
        for param_name, param in signature.parameters.items():
            annotation = hints.get(param_name, param.annotation)
            if param_name == "ctx" or _is_context_type(annotation):
                context_param = param_name
                continue
            properties[param_name] = _annotation_schema(annotation)
            if param.default is inspect.Parameter.empty:
                required.append(param_name)
        parameters: dict[str, Any] = {
            "type": "object",
            "properties": properties,
            "additionalProperties": additional_properties,
        }
        if required:
            parameters["required"] = required
        jsonschema.Draft202012Validator.check_schema(parameters)
        spec = ToolSpec(
            name=tool_name,
            description=summary,
            parameters=parameters,
            mode=ToolExecutionMode(mode),
            resources=tuple(resources),
            timeout_seconds=timeout_seconds,
            result_mode=ToolResultMode(result_mode),
            effect=ToolEffect(effect),
            approval=approval,
        )
        is_async = inspect.iscoroutinefunction(target)
        accepts_var_kwargs = any(
            p.kind is inspect.Parameter.VAR_KEYWORD
            for p in signature.parameters.values()
        )

        async def adapted(
            arguments: Mapping[str, Any], ctx: ToolContext
        ) -> Any:
            kwargs = (
                dict(arguments)
                if accepts_var_kwargs
                else {k: v for k, v in arguments.items() if k in properties}
            )
            if context_param is not None:
                kwargs[context_param] = ctx
            if is_async:
                return await target(**kwargs)
            return await asyncio.to_thread(target, **kwargs)

        target.spec = spec  # type: ignore[attr-defined]
        target._nextloop_handler = adapted  # type: ignore[attr-defined]
        return cast("DecoratedTool", target)

    return decorate(fn) if fn is not None else decorate


@lru_cache(maxsize=128)
def _validator_for_schema(schema: str) -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(json.loads(schema))


def _validator_for_spec(spec: ToolSpec) -> jsonschema.Draft202012Validator:
    cached = cast(
        "tuple[Mapping[str, Any], jsonschema.Draft202012Validator] | None",
        getattr(spec, "_validator_snapshot", None),
    )
    if cached is not None and cached[0] == spec.parameters:
        return cached[1]
    validator = _validator_for_schema(
        json.dumps(spec.parameters, sort_keys=True, separators=(",", ":"))
    )
    object.__setattr__(
        spec, "_validator_snapshot", (dict(spec.parameters), validator)
    )
    return validator


def validate_calls(
    calls: Sequence[ToolCall], specs: Mapping[str, ToolSpec]
) -> tuple[tuple[ValidatedCall, ...], tuple[ValidationIssue, ...]]:
    validated = []
    issues = []
    seen_ids: set[str] = set()
    for index, call in enumerate(calls):
        # bits:allow(BCS007): Python has no brace blocks
        call_id = call.call_id or f"unidentified_call_{index}"
        if not call.call_id:
            issues.append(
                ValidationIssue(
                    call_id, call.name, "Tool Call identity is empty"
                )
            )
        elif call.call_id in seen_ids:
            issues.append(
                ValidationIssue(
                    call_id, call.name, "Tool Call identity is duplicated"
                )
            )
        seen_ids.add(call.call_id)
        spec = specs.get(call.name)
        if spec is None:
            issues.append(
                ValidationIssue(call_id, call.name, "Unknown Tool name")
            )
            continue
        try:
            arguments = json.loads(call.arguments)
        except (json.JSONDecodeError, TypeError) as exc:
            issues.append(
                ValidationIssue(
                    call_id, call.name, f"Invalid argument JSON: {exc}"
                )
            )
            continue
        if not isinstance(arguments, dict):
            issues.append(
                ValidationIssue(
                    call_id, call.name, "Tool arguments must be a JSON object"
                )
            )
            continue
        validator = _validator_for_spec(spec)
        for error in sorted(
            validator.iter_errors(arguments), key=lambda item: list(item.path)
        ):
            # bits:allow(BCS007): Python has no brace blocks
            path = "$" + "".join(
                f"[{part}]" if isinstance(part, int) else f".{part}"
                for part in error.path
            )
            issues.append(
                ValidationIssue(call_id, call.name, f"{path}: {error.message}")
            )
        validated.append(
            ValidatedCall(call=call, spec=spec, arguments=arguments)
        )
    return tuple(validated), tuple(issues)


class ToolRegistry:
    def __init__(self) -> None:
        self._specs: dict[str, ToolSpec] = {}
        self._handlers: dict[str, ToolHandler] = {}

    def register(self, spec: ToolSpec, handler: ToolHandler) -> None:
        if spec.name in self._specs:
            raise ValueError(f"Duplicate Tool name: {spec.name}")
        if spec.timeout_seconds is not None and not inspect.iscoroutinefunction(
            handler
        ):
            raise TypeError(
                f"Tool {spec.name} requires an async handler when timeout is configured"
            )
        self._specs[spec.name] = spec
        self._handlers[spec.name] = handler

    def tool(
        self, **options: Any
    ) -> Callable[[Callable[..., Any]], DecoratedTool]:
        def register_fn(fn: Callable[..., Any]) -> DecoratedTool:
            definition = cast("DecoratedTool", tool(fn, **options))
            self.register(definition.spec, definition._nextloop_handler)
            return definition

        return register_fn

    @classmethod
    def from_callables(cls, fns: Sequence[Callable[..., Any]]) -> ToolRegistry:
        registry = cls()
        for fn in fns:
            definition = (
                fn
                if hasattr(fn, "spec") and hasattr(fn, "_nextloop_handler")
                else tool(fn)
            )
            decorated = cast("DecoratedTool", definition)
            registry.register(decorated.spec, decorated._nextloop_handler)
        return registry

    def catalog(self) -> Sequence[ToolSpec]:
        return tuple(self._specs.values())

    def validate(
        self, calls: Sequence[ToolCall]
    ) -> tuple[tuple[ValidatedCall, ...], tuple[ValidationIssue, ...]]:
        return validate_calls(calls, self._specs)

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
        spec = self._specs[call.name]
        if cancel.is_set():
            return Cancelled(
                settled=True,
                partial_content="Cancelled before Tool handler execution",
            )
        handler = self._handlers[call.name]
        try:
            operation = handler(
                arguments,
                ToolContext(
                    session_id,
                    turn,
                    step,
                    cancel,
                    operation_id=call.operation_id,
                ),
            )
            if inspect.isawaitable(operation):
                cancellable = await_with_cancel(
                    operation, cancel, asyncio.CancelledError
                )
                if spec.timeout_seconds is not None:
                    cancellable = asyncio.wait_for(
                        cancellable, timeout=spec.timeout_seconds
                    )
                value = await cancellable
            else:
                value = operation
            if isinstance(value, (Completed, Cancelled, UncertainHanging)):
                return value
            from ..contracts import Skipped, UncertainSettled

            if isinstance(value, (Skipped, UncertainSettled)):
                return value
            if isinstance(value, str):
                return Completed(value)
            return Completed(str(value), structured=value)
        except TimeoutError:
            return UncertainHanging(
                f"Tool {call.name} timed out; external effects are unknown",
                resource_locks=spec.uncertain_resources,
            )
        except asyncio.CancelledError:
            return Cancelled(
                settled=False,
                partial_content="Tool handler was cancelled; external effects are unknown",
                resource_locks=spec.uncertain_resources,
            )
        except Exception as exc:
            return Completed(f"{type(exc).__name__}: {exc}", is_error=True)
