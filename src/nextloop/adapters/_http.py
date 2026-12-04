from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from ..contracts import (
    CandidateRequest,
    ModelResponse,
    merge_parameters,
)
from ._parameters import check_reserved_parameters


class AsyncClientOwner:
    def __init__(
        self, external: httpx.AsyncClient | None, timeout_seconds: float
    ) -> None:
        self._external = external
        self._timeout_seconds = timeout_seconds
        self._owned: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()

    async def client(self) -> httpx.AsyncClient:
        if self._external is not None:
            return self._external
        if self._owned is None:
            async with self._lock:
                if self._owned is None:
                    self._owned = httpx.AsyncClient(
                        timeout=self._timeout_seconds
                    )
        return self._owned

    async def close(self) -> None:
        async with self._lock:
            client, self._owned = self._owned, None
        if client is not None:
            await client.aclose()


class SSEProvider:
    def __init__(
        self,
        *,
        model_id: str,
        base_url: str,
        api_key: str,
        default_parameters: Mapping[str, Any] | None = None,
        timeout_seconds: float = 60.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.model_id = model_id
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        check_reserved_parameters(
            {} if default_parameters is None else default_parameters
        )
        self.default_parameters = merge_parameters(default_parameters)
        self.timeout_seconds = timeout_seconds
        self.http_client = http_client
        self._clients = AsyncClientOwner(http_client, timeout_seconds)

    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        return await self._complete(request, attempt=attempt, cancel=cancel)

    async def complete_with_preview(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None],
    ) -> ModelResponse:
        return await self._complete(
            request, attempt=attempt, cancel=cancel, emit=emit
        )

    async def _complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> ModelResponse:
        raise NotImplementedError

    async def close(self) -> None:
        await self._clients.close()

    @staticmethod
    def is_retryable_status(status_code: int) -> bool:
        return status_code in (408, 409, 429) or status_code >= 500

    @staticmethod
    def parse_retry_after(headers: Mapping[str, str]) -> float | None:
        raw = headers.get("retry-after")
        if raw is None:
            return None
        try:
            value = float(raw.strip())
        except ValueError:
            return None
        return max(0.0, value)
