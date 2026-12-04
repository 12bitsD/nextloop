from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable

from ..contracts import CandidateRequest, ModelResponse


class CallableProvider:
    def __init__(
        self,
        fn: Callable[
            [CandidateRequest],
            str | ModelResponse | Awaitable[str | ModelResponse],
        ],
    ) -> None:
        self._fn = fn

    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        result = self._fn(request)
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, ModelResponse):
            return result
        return ModelResponse(content=str(result))


def provider_from_callable(
    fn: Callable[
        [CandidateRequest], str | ModelResponse | Awaitable[str | ModelResponse]
    ],
) -> CallableProvider:
    return CallableProvider(fn)
