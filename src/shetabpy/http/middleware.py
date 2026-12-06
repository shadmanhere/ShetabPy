"""Zero-buffering ASGI 3.0 async middleware pipeline and @UseMiddleware decorator."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Protocol

from shetabpy.core.asgi import HTTPHandler
from shetabpy.core.metadata import MIDDLEWARE_META_ATTR, MiddlewareMetadata
from shetabpy.exceptions import RouteValidationError

Middleware = Callable[[HTTPHandler], HTTPHandler]


class MiddlewareDecorator(Protocol):
    """Protocol preserving the decorated route or controller's exact static type."""

    def __call__[TTarget: Callable[..., object]](self, target: TTarget) -> TTarget: ...


def build_middleware_chain(
    handler: HTTPHandler,
    middlewares: Sequence[Middleware],
) -> HTTPHandler:
    """Wrap *handler* with *middlewares* so the first middleware is outermost."""
    current = handler
    for middleware in reversed(middlewares):
        current = middleware(current)
    return current


def UseMiddleware(*middlewares: Middleware) -> MiddlewareDecorator:
    """Attach route- or controller-scoped ASGI middlewares without mutating global state."""
    if not middlewares:
        raise RouteValidationError("@UseMiddleware requires at least one middleware.")
    for mw in middlewares:
        if not callable(mw):
            raise RouteValidationError(f"Middleware {mw!r} is not callable.")
    attached = tuple(middlewares)

    def decorator[TTarget: Callable[..., object]](target: TTarget) -> TTarget:
        existing = get_middleware_metadata(target)
        merged = (*attached, *existing)
        setattr(target, MIDDLEWARE_META_ATTR, MiddlewareMetadata(middlewares=merged))
        return target

    return decorator


def get_middleware_metadata(obj: object) -> tuple[Middleware, ...]:
    """Return attached ASGI middlewares from *obj*, or an empty tuple."""
    raw = getattr(obj, MIDDLEWARE_META_ATTR, None)
    if isinstance(raw, MiddlewareMetadata):
        return raw.middlewares
    return ()
