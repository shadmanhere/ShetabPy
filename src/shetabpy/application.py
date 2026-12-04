"""ShetabPy ASGI application entrypoint and request/exception dispatch."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from types import TracebackType
from uuid import uuid4

from shetabpy.config import ShetabConfig
from shetabpy.core.asgi import (
    HTTPHandler,
    HTTPScope,
    Receive,
    Scope,
    Send,
    encode_headers,
    extract_header,
    is_http_scope,
    is_lifespan_scope,
    send_json_bytes,
)
from shetabpy.core.context import AppState, RequestContext, request_context_scope
from shetabpy.core.lifecycle import LifecycleHook, LifecycleManager
from shetabpy.exceptions import HTTPException, serialize_error
from shetabpy.logging import configure_logging

ExceptionHandler = Callable[[HTTPScope, Exception, Send], Awaitable[None]]


async def _default_http_handler(scope: HTTPScope, receive: Receive, send: Send) -> None:
    del scope, receive, send
    raise HTTPException(status_code=404, detail="Not Found", error_code="not_found")


class Shetab:
    """Core ASGI 3.0 application container with isolated per-instance state."""

    def __init__(
        self,
        *,
        config: ShetabConfig | None = None,
        debug: bool | None = None,
        http_handler: HTTPHandler | None = None,
    ) -> None:
        if config is None:
            resolved_config = ShetabConfig(debug=debug) if debug is not None else ShetabConfig()
        elif debug is not None:
            resolved_config = config.model_copy(update={"debug": debug})
        else:
            resolved_config = config

        self.config: ShetabConfig = resolved_config
        self.logger: logging.Logger = configure_logging(
            self.config,
            logger_name=f"shetabpy.app.{id(self)}",
        )
        self.lifecycle: LifecycleManager = LifecycleManager()
        self.state: AppState = AppState()
        self._exception_handlers: dict[type[Exception], ExceptionHandler] = {}
        self._http_handler: HTTPHandler = (
            http_handler if http_handler is not None else _default_http_handler
        )

    def on_startup(self, hook: LifecycleHook) -> LifecycleHook:
        """Register an application startup hook (executed in FIFO order)."""
        return self.lifecycle.on_startup(hook)

    def on_shutdown(self, hook: LifecycleHook) -> LifecycleHook:
        """Register an application shutdown hook (executed in LIFO order)."""
        return self.lifecycle.on_shutdown(hook)

    def set_http_handler(self, handler: HTTPHandler) -> HTTPHandler:
        """Assign the primary HTTP ASGI handler for this application."""
        self._http_handler = handler
        return handler

    def exception_handler[TExc: Exception](
        self,
        exc_type: type[TExc],
    ) -> Callable[
        [Callable[[HTTPScope, TExc, Send], Awaitable[None]]],
        Callable[[HTTPScope, TExc, Send], Awaitable[None]],
    ]:
        """Register a typed exception handler for *exc_type* and its subclasses."""

        def decorator(
            handler: Callable[[HTTPScope, TExc, Send], Awaitable[None]],
        ) -> Callable[[HTTPScope, TExc, Send], Awaitable[None]]:
            async def _adapter(scope: HTTPScope, exc: Exception, send: Send) -> None:
                if isinstance(exc, exc_type):
                    await handler(scope, exc, send)
                    return
                raise exc

            self._exception_handlers[exc_type] = _adapter
            return handler

        return decorator

    async def startup(self) -> None:
        """Run all application startup hooks."""
        await self.lifecycle.startup()

    async def shutdown(self) -> None:
        """Run all application shutdown hooks."""
        await self.lifecycle.shutdown()

    async def __aenter__(self) -> Shetab:
        await self.startup()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        del exc_type, exc, tb
        await self.shutdown()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if is_lifespan_scope(scope):
            await self.lifecycle.handle_lifespan(scope, receive, send)
            return

        if is_http_scope(scope):
            await self._handle_http(scope, receive, send)
            return

        scope_type = scope.get("type")
        raise NotImplementedError(
            f"ASGI scope type {scope_type!r} is not supported in Phase 1 foundation."
        )

    async def _handle_http(self, scope: HTTPScope, receive: Receive, send: Send) -> None:
        request_id = extract_header(scope, b"x-request-id") or uuid4().hex
        context = RequestContext(
            request_id=request_id,
            method=scope["method"],
            path=scope["path"],
        )
        with request_context_scope(context):
            try:
                await self._http_handler(scope, receive, send)
            except Exception as exc:
                await self._handle_exception(scope, exc, send, request_id)

    def _resolve_exception_handler(self, exc: Exception) -> ExceptionHandler | None:
        for cls in type(exc).__mro__:
            if issubclass(cls, Exception):
                handler = self._exception_handlers.get(cls)
                if handler is not None:
                    return handler
        return None

    async def _handle_exception(
        self,
        scope: HTTPScope,
        exc: Exception,
        send: Send,
        request_id: str,
    ) -> None:
        custom_handler = self._resolve_exception_handler(exc)
        if custom_handler is not None:
            try:
                await custom_handler(scope, exc, send)
                return
            except Exception as handler_exc:
                self.logger.exception(
                    "Custom exception handler failed",
                    extra={
                        "request_id": request_id,
                        "method": scope["method"],
                        "path": scope["path"],
                    },
                    exc_info=handler_exc,
                )
                exc = handler_exc

        if isinstance(exc, HTTPException):
            body = serialize_error(
                exc.status_code,
                exc.detail,
                code=exc.error_code,
            )
            await send_json_bytes(
                send,
                exc.status_code,
                body,
                extra_headers=encode_headers(exc.headers),
            )
            return

        self.logger.exception(
            "Unhandled exception during HTTP request",
            extra={"request_id": request_id, "method": scope["method"], "path": scope["path"]},
            exc_info=exc,
        )
        debug_detail = f"{type(exc).__name__}: {exc}" if self.config.expose_error_details else None
        body = serialize_error(
            500,
            "Internal Server Error",
            code="internal_server_error",
            debug_detail=debug_detail,
        )
        await send_json_bytes(send, 500, body)
