"""Graceful shutdown coordination and in-flight request draining."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from shetabpy.core.asgi import HTTPHandler, HTTPScope, Receive, Send
from shetabpy.exceptions import HTTPException
from shetabpy.http.middleware import Middleware


class ShutdownController:
    """Tracks active HTTP requests and drains them cleanly during shutdown."""

    def __init__(self) -> None:
        self._active_requests: int = 0
        self._draining: bool = False
        self._drained: asyncio.Event = asyncio.Event()
        self._drained.set()

    @property
    def active_requests(self) -> int:
        """Return the number of currently executing HTTP requests."""
        return self._active_requests

    @property
    def is_draining(self) -> bool:
        """Return True once shutdown draining has started."""
        return self._draining

    def reset(self) -> None:
        """Reset draining state (primarily for isolated tests)."""
        self._draining = False
        self._active_requests = 0
        self._drained.set()

    def middleware(
        self,
        bypass_paths: Sequence[str] = ("/healthz", "/readyz"),
    ) -> Middleware:
        """Return an ASGI middleware rejecting new traffic while draining."""
        bypass_set = frozenset(bypass_paths)

        def wrapper(next_handler: HTTPHandler) -> HTTPHandler:
            async def call(scope: HTTPScope, receive: Receive, send: Send) -> None:
                if self._draining and scope["path"] not in bypass_set:
                    raise HTTPException(
                        503,
                        "Server is shutting down.",
                        headers={"Retry-After": "5"},
                        error_code="service_unavailable",
                    )

                self._active_requests += 1
                self._drained.clear()
                try:
                    await next_handler(scope, receive, send)
                finally:
                    self._active_requests -= 1
                    if self._active_requests == 0:
                        self._drained.set()

            return call

        return wrapper

    async def drain(self, timeout: float = 30.0) -> bool:  # noqa: ASYNC109
        """Stop accepting new traffic and wait up to *timeout* seconds for completion."""
        self._draining = True
        if self._active_requests == 0:
            self._drained.set()
            return True
        try:
            async with asyncio.timeout(timeout):
                await self._drained.wait()
        except TimeoutError:
            return False
        return True
