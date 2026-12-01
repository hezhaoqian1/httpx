from __future__ import annotations

import inspect
import typing

from .._models import Request, Response
from .base import AsyncBaseTransport, BaseTransport

SyncHandler = typing.Callable[[Request], Response]
AsyncHandler = typing.Callable[[Request], typing.Coroutine[None, None, Response]]


__all__ = ["MockTransport"]


class MockTransport(AsyncBaseTransport, BaseTransport):
    def __init__(self, handler: SyncHandler | AsyncHandler) -> None:
        if not callable(handler):
            raise TypeError(
                f"MockTransport handler must be callable, got {type(handler).__name__}."
            )
        self.handler = handler

    def handle_request(
        self,
        request: Request,
    ) -> Response:
        request.read()
        response: object = self.handler(request)
        if isinstance(response, Response):
            return response
        if inspect.isawaitable(response):
            if inspect.iscoroutine(response):
                response.close()
            raise TypeError("Cannot use an async handler in a sync Client")
        raise TypeError(
            f"MockTransport handler must return a Response, "
            f"got {type(response).__name__}"
        )

    async def handle_async_request(
        self,
        request: Request,
    ) -> Response:
        await request.aread()
        response: object = self.handler(request)

        # Allow handler to *optionally* be an `async` function.
        # If it is, then the `response` variable needs to be awaited to actually
        # return the result.
        if isinstance(response, Response):
            return response
        if inspect.isawaitable(response):
            response = await response
            if isinstance(response, Response):
                return response
            if inspect.iscoroutine(response):
                response.close()
        raise TypeError(
            f"MockTransport handler must return a Response, "
            f"got {type(response).__name__}"
        )
