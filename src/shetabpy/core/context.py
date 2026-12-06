"""Instance-scoped application state and per-request execution context."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass

from shetabpy.core.metadata import RenderMode


class AppState:
    """Instance-scoped key-value store for application-level resources."""

    def __init__(self) -> None:
        self._items: dict[str, object] = {}

    def get(self, key: str, default: object = None) -> object:
        """Return the value stored at *key*, or *default* if absent."""
        return self._items.get(key, default)

    def get_typed[T](self, key: str, expected_type: type[T]) -> T:
        """Return the value at *key*, verifying it is an instance of *expected_type*."""
        if key not in self._items:
            raise KeyError(f"Application state key {key!r} is not set.")
        value = self._items[key]
        if not isinstance(value, expected_type):
            raise TypeError(
                f"Application state key {key!r} expected {expected_type.__name__}, "
                f"got {type(value).__name__}."
            )
        return value

    def set(self, key: str, value: object) -> None:
        """Store *value* under *key*."""
        self._items[key] = value

    def delete(self, key: str) -> None:
        """Remove *key* if present."""
        self._items.pop(key, None)

    def contains(self, key: str) -> bool:
        """Return True if *key* exists in the state store."""
        return key in self._items

    def clear(self) -> None:
        """Remove all stored entries."""
        self._items.clear()


@dataclass(frozen=True, slots=True)
class RequestContext:
    """Immutable metadata describing the active HTTP request."""

    request_id: str
    method: str
    path: str
    trusted_proxies: tuple[str, ...] = ()


_current_request_context: ContextVar[RequestContext | None] = ContextVar(
    "shetab_request_context",
    default=None,
)


def get_request_context() -> RequestContext | None:
    """Return the active RequestContext for the current async task, if any."""
    return _current_request_context.get()


def set_request_context(context: RequestContext) -> Token[RequestContext | None]:
    """Bind *context* to the current async task and return the reset token."""
    return _current_request_context.set(context)


def reset_request_context(token: Token[RequestContext | None]) -> None:
    """Restore the previous RequestContext using *token*."""
    _current_request_context.reset(token)


@contextmanager
def request_context_scope(context: RequestContext) -> Generator[RequestContext]:
    """Bind *context* for the duration of a request and always restore on exit."""
    token = _current_request_context.set(context)
    try:
        yield context
    finally:
        _current_request_context.reset(token)


_current_render_mode: ContextVar[RenderMode | None] = ContextVar(
    "shetab_render_mode",
    default=None,
)


def get_active_render_mode() -> RenderMode | None:
    """Return the active RenderMode for the current HTTP request task, if any."""
    return _current_render_mode.get()


def set_active_render_mode(mode: RenderMode | None) -> Token[RenderMode | None]:
    """Bind *mode* to the current async task and return the reset token."""
    return _current_render_mode.set(mode)


def reset_active_render_mode(token: Token[RenderMode | None]) -> None:
    """Restore the previous RenderMode using *token*."""
    _current_render_mode.reset(token)
