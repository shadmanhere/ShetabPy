"""Zero-buffering ASGI 3.0 async middleware pipeline."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from shetabpy.core.asgi import HTTPHandler

Middleware = Callable[[HTTPHandler], HTTPHandler]


def build_middleware_chain(
    handler: HTTPHandler,
    middlewares: Sequence[Middleware],
) -> HTTPHandler:
    """Wrap *handler* with *middlewares* so the first middleware is outermost."""
    current = handler
    for middleware in reversed(middlewares):
        current = middleware(current)
    return current
