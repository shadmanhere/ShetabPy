"""Double-submit cookie CSRF configuration, @Csrf / @CsrfExempt decorators, and validation."""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Protocol, cast, overload
from urllib.parse import parse_qs

from shetabpy.core.asgi import ASGIEvent, ASGIHeader, HTTPHandler, HTTPScope, Receive, Send
from shetabpy.core.context import set_active_render_mode
from shetabpy.core.metadata import (
    CSRF_EXEMPT_META_ATTR,
    CSRF_META_ATTR,
    CsrfExemptMetadata,
    CsrfMetadata,
    RenderMode,
)
from shetabpy.exceptions import ClientDisconnect, ConfigurationError, HTTPException
from shetabpy.http.headers import Headers, SameSite, format_set_cookie, parse_cookies
from shetabpy.http.middleware import Middleware

_current_csrf_token: ContextVar[str | None] = ContextVar("shetab_csrf_token", default=None)
_csrf_cookie_issued: ContextVar[bool] = ContextVar("shetab_csrf_cookie_issued", default=False)


def _validate_token_str(value: str, label: str) -> None:
    if not value.strip():
        raise ConfigurationError(f"CSRFConfig.{label} must not be empty.")
    if "\r" in value or "\n" in value or "\x00" in value:
        raise ConfigurationError(f"Invalid control character in CSRFConfig.{label}.")


@dataclass(frozen=True, slots=True)
class CSRFConfig:
    """Configuration for double-submit cookie CSRF protection on a Shetab instance."""

    cookie_name: str = "shetab_csrf"
    header_name: str = "x-csrf-token"
    form_field: str = "csrf_token"
    cookie_path: str = "/"
    cookie_domain: str | None = None
    cookie_secure: bool = False
    cookie_httponly: bool = False
    cookie_samesite: SameSite = "lax"
    cookie_max_age: int | None = None
    exempt_methods: tuple[str, ...] = ("GET", "HEAD", "OPTIONS", "TRACE")
    token_bytes: int = 32

    def __post_init__(self) -> None:
        _validate_token_str(self.cookie_name, "cookie_name")
        _validate_token_str(self.header_name, "header_name")
        _validate_token_str(self.form_field, "form_field")
        _validate_token_str(self.cookie_path, "cookie_path")
        if self.cookie_domain is not None:
            _validate_token_str(self.cookie_domain, "cookie_domain")
        if self.token_bytes < 16:
            raise ConfigurationError("CSRFConfig.token_bytes must be >= 16.")
        object.__setattr__(self, "header_name", self.header_name.strip().lower())
        object.__setattr__(
            self,
            "exempt_methods",
            tuple(m.strip().upper() for m in self.exempt_methods if m.strip()),
        )


def generate_csrf_token(nbytes: int = 32) -> str:
    """Generate a cryptographically random URL-safe CSRF token."""
    return secrets.token_urlsafe(nbytes)


def get_csrf_token() -> str | None:
    """Return the active CSRF token for the current request task, if available."""
    return _current_csrf_token.get()


class CsrfDecorator(Protocol):
    """Protocol preserving the decorated route handler or controller's static type."""

    def __call__[TTarget: Callable[..., object]](self, target: TTarget) -> TTarget: ...


@overload
def Csrf[TTarget: Callable[..., object]](target: TTarget, /) -> TTarget: ...


@overload
def Csrf(target: None = None, /) -> CsrfDecorator: ...


def Csrf(
    target: Callable[..., object] | None = None,
    /,
) -> Callable[..., object] | CsrfDecorator:
    """Require CSRF validation on unsafe methods for a route handler or @Controller class."""
    meta = CsrfMetadata()

    def decorator[TTarget: Callable[..., object]](item: TTarget) -> TTarget:
        setattr(item, CSRF_META_ATTR, meta)
        return item

    if target is not None:
        return decorator(target)
    return decorator


@overload
def CsrfExempt[TTarget: Callable[..., object]](target: TTarget, /) -> TTarget: ...


@overload
def CsrfExempt(target: None = None, /) -> CsrfDecorator: ...


def CsrfExempt(
    target: Callable[..., object] | None = None,
    /,
) -> Callable[..., object] | CsrfDecorator:
    """Opt a route handler or @Controller class out of CSRF validation."""
    meta = CsrfExemptMetadata()

    def decorator[TTarget: Callable[..., object]](item: TTarget) -> TTarget:
        setattr(item, CSRF_EXEMPT_META_ATTR, meta)
        return item

    if target is not None:
        return decorator(target)
    return decorator


def _format_csrf_set_cookie(config: CSRFConfig, token: str) -> bytes:
    header_str = format_set_cookie(
        config.cookie_name,
        token,
        max_age=config.cookie_max_age,
        path=config.cookie_path,
        domain=config.cookie_domain,
        secure=config.cookie_secure,
        httponly=config.cookie_httponly,
        samesite=config.cookie_samesite,
    )
    return header_str.encode("latin-1")


def _wrap_send_with_csrf_cookie(send: Send, set_cookie_bytes: bytes) -> Send:
    async def _wrapped_send(message: dict[str, object]) -> None:
        if message.get("type") == "http.response.start":
            raw_headers = message.get("headers")
            existing: list[ASGIHeader] = (
                list(cast("Iterable[ASGIHeader]", raw_headers)) if raw_headers is not None else []
            )
            updated = dict(message)
            updated["headers"] = [*existing, (b"set-cookie", set_cookie_bytes)]
            await send(updated)
            return
        await send(message)

    return _wrapped_send


def csrf_cookie_middleware(config: CSRFConfig) -> Middleware:
    """Create app middleware that binds the CSRF cookie token and issues it on safe methods."""
    exempt_set = frozenset(config.exempt_methods)

    def _middleware(next_handler: HTTPHandler) -> HTTPHandler:
        async def _wrapped(scope: HTTPScope, receive: Receive, send: Send) -> None:
            headers = Headers(scope.get("headers", ()))
            cookies = parse_cookies(headers.get("cookie"))
            existing_token = cookies.get(config.cookie_name)
            is_safe = scope["method"].upper() in exempt_set

            issued_now = False
            active_token = existing_token
            if is_safe and not active_token:
                active_token = generate_csrf_token(config.token_bytes)
                issued_now = True

            token_handle = _current_csrf_token.set(active_token)
            issued_handle = _csrf_cookie_issued.set(issued_now)
            try:
                target_send = (
                    _wrap_send_with_csrf_cookie(send, _format_csrf_set_cookie(config, active_token))
                    if issued_now and active_token is not None
                    else send
                )
                await next_handler(scope, receive, target_send)
            finally:
                _csrf_cookie_issued.reset(issued_handle)
                _current_csrf_token.reset(token_handle)

        return _wrapped

    return _middleware


async def _read_body_limited(receive: Receive, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        event = await receive()
        event_type = event.get("type")
        if event_type == "http.disconnect":
            raise ClientDisconnect("Client disconnected while reading request body.")
        if event_type != "http.request":
            continue
        raw_chunk = event.get("body", b"")
        chunk = raw_chunk if isinstance(raw_chunk, bytes) else b""
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                413,
                "Request body exceeds maximum allowed size.",
                error_code="payload_too_large",
            )
        if chunk:
            chunks.append(chunk)
        if not event.get("more_body", False):
            break
    return b"".join(chunks)


def _make_replay_receive(body_bytes: bytes, downstream_receive: Receive) -> Receive:
    sent = False

    async def _replay_receive() -> ASGIEvent:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        return await downstream_receive()

    return _replay_receive


_RouteDispatch = Callable[[HTTPScope, Receive, Send, dict[str, str]], Awaitable[None]]


def wrap_route_handler_with_csrf(
    route_handler: _RouteDispatch,
    config: CSRFConfig,
    *,
    max_body_bytes: int = 1_048_576,
    render_mode: RenderMode | None = None,
    set_render_mode: bool = False,
) -> _RouteDispatch:
    """Wrap a compiled route dispatch callable with CSRF cookie issuance and validation."""
    exempt_set = frozenset(config.exempt_methods)

    async def _csrf_dispatch(
        scope: HTTPScope,
        receive: Receive,
        send: Send,
        path_params: dict[str, str],
    ) -> None:
        if set_render_mode:
            set_active_render_mode(render_mode)

        headers = Headers(scope.get("headers", ()))
        cookies = parse_cookies(headers.get("cookie"))
        cookie_token = cookies.get(config.cookie_name)

        if scope["method"].upper() in exempt_set:
            if _current_csrf_token.get() is not None:
                await route_handler(scope, receive, send, path_params)
                return

            active_token = cookie_token or generate_csrf_token(config.token_bytes)
            issued_here = not bool(cookie_token) and not _csrf_cookie_issued.get()
            token_handle = _current_csrf_token.set(active_token)
            try:
                target_send = (
                    _wrap_send_with_csrf_cookie(send, _format_csrf_set_cookie(config, active_token))
                    if issued_here
                    else send
                )
                await route_handler(scope, receive, target_send, path_params)
            finally:
                _current_csrf_token.reset(token_handle)
            return

        submitted_token = headers.get(config.header_name)
        target_receive = receive
        if submitted_token is None:
            content_type = headers.get("content-type", "")
            media_type = content_type.split(";", 1)[0].strip().lower()
            if media_type == "application/x-www-form-urlencoded":
                body_bytes = await _read_body_limited(receive, max_body_bytes)
                target_receive = _make_replay_receive(body_bytes, receive)
                if body_bytes:
                    form_vals = parse_qs(
                        body_bytes.decode("latin-1"),
                        keep_blank_values=True,
                    ).get(config.form_field)
                    if form_vals:
                        submitted_token = form_vals[-1]

        if (
            not cookie_token
            or not submitted_token
            or not secrets.compare_digest(cookie_token, submitted_token)
        ):
            raise HTTPException(
                403,
                "CSRF token missing or invalid.",
                error_code="csrf_invalid",
            )

        token_handle = _current_csrf_token.set(cookie_token)
        try:
            await route_handler(scope, target_receive, send, path_params)
        finally:
            _current_csrf_token.reset(token_handle)

    return _csrf_dispatch
