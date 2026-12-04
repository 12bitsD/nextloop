from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable
from typing import TypeVar

T = TypeVar("T")


async def await_with_cancel(
    awaitable: Awaitable[T],
    cancel: asyncio.Event,
    cancelled: type[BaseException],
) -> T:
    if cancel.is_set():
        if inspect.iscoroutine(awaitable):
            awaitable.close()
        raise cancelled()
    operation = asyncio.ensure_future(awaitable)
    cancellation = asyncio.create_task(cancel.wait())
    try:
        await asyncio.wait(
            (operation, cancellation), return_when=asyncio.FIRST_COMPLETED
        )
        if operation.done():
            return operation.result()
        operation.cancel()
        await asyncio.gather(operation, return_exceptions=True)
        raise cancelled()
    finally:
        if not cancellation.done():
            cancellation.cancel()
        if not operation.done():
            operation.cancel()
            await asyncio.gather(
                operation, cancellation, return_exceptions=True
            )
        else:
            await asyncio.gather(cancellation, return_exceptions=True)
