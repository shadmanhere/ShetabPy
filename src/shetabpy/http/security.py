"""Core security middlewares (CORS, security headers, size limits) and auth hooks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Protocol, cast

from shetabpy.core.asgi import ASGIEvent, ASGIHeader, HTTPHandler, HTTPScope, Receive, Send
from shetabpy.exceptions import ConfigurationError, HTTPException
from shetabpy.http.headers import Headers, MutableHeaders
from shetabpy.http.middleware import Middleware
from shetabpy.http.request import Request


@dataclass(frozen=True, slots=True)
class CORSConfig:
    """Configuration for Cross-Origin Resource Sharing (CORS) middleware."""

    allow_origins: tuple[str, ...] = ()
    allow_methods: tuple[str, ...] = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
    allow_headers: tuple[str, ...] = ("Authorization", "Content-Type")
    expose_headers: tuple[str, ...] = ()
    allow_credentials: bool = False
    max_age: int = 600

    def __post_init__(self) -> None:
        if self.allow_credentials and "*" in self.allow_origins:
            raise ConfigurationError(
                "CORSConfig cannot combine allow_credentials=True with wildcard '*' origin."
            )


def _is_origin_allowed(origin: str, config: CORSConfig) -> bool:
    return "*" in config.allow_origins or origin in config.allow_origins


def cors_middleware(config: CORSConfig) -> Middleware:
    """Return an ASGI CORS middleware enforcing *config*."""
    allow_methods_str = ", ".join(m.upper() for m in config.allow_methods)
    allow_headers_str = ", ".join(config.allow_headers)
    expose_headers_str = ", ".join(config.expose_headers)

    def _apply_cors_headers(headers: MutableHeaders, origin: str) -> None:
        if "*" in config.allow_origins and not config.allow_credentials:
            headers.set("access-control-allow-origin", "*")
        else:
            headers.set("access-control-allow-origin", origin)
            existing_vary = headers.get("vary")
            if existing_vary:
                if "origin" not in existing_vary.lower():
                    headers.set("vary", f"{existing_vary}, Origin")
            else:
                headers.set("vary", "Origin")

        if config.allow_credentials:
            headers.set("access-control-allow-credentials", "true")
        if expose_headers_str:
            headers.set("access-control-expose-headers", expose_headers_str)

    def wrapper(next_handler: HTTPHandler) -> HTTPHandler:
        async def middleware(scope: HTTPScope, receive: Receive, send: Send) -> None:
            req_headers = Headers(scope.get("headers", ()))
            origin = req_headers.get("origin")

            if origin is None:
                await next_handler(scope, receive, send)
                return

            if (
                scope["method"] == "OPTIONS"
                and req_headers.get("access-control-request-method") is not None
            ):
                if not _is_origin_allowed(origin, config):
                    raise HTTPException(
                        403,
                        "CORS origin not allowed.",
                        error_code="cors_forbidden",
                    )
                requested_method = req_headers.get("access-control-request-method", "").upper()
                if requested_method and requested_method not in {
                    m.upper() for m in config.allow_methods
                }:
                    raise HTTPException(
                        403,
                        f"CORS method {requested_method!r} not allowed.",
                        error_code="cors_forbidden",
                    )

                preflight_headers = MutableHeaders()
                _apply_cors_headers(preflight_headers, origin)
                preflight_headers.set("access-control-allow-methods", allow_methods_str)
                if allow_headers_str:
                    preflight_headers.set("access-control-allow-headers", allow_headers_str)
                preflight_headers.set("access-control-max-age", str(config.max_age))
                preflight_headers.set("content-length", "0")
                await send(
                    {
                        "type": "http.response.start",
                        "status": 204,
                        "headers": preflight_headers.to_asgi(),
                    }
                )
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                return

            if not _is_origin_allowed(origin, config):
                await next_handler(scope, receive, send)
                return

            async def send_with_cors(message: dict[str, object]) -> None:
                if message.get("type") == "http.response.start":
                    raw_headers = cast("list[ASGIHeader]", message.get("headers", []))
                    resp_headers = MutableHeaders(raw_headers)
                    _apply_cors_headers(resp_headers, origin)
                    message = {**message, "headers": resp_headers.to_asgi()}
                await send(message)

            await next_handler(scope, receive, send_with_cors)

        return middleware

    return wrapper


@dataclass(frozen=True, slots=True)
class SecurityHeadersConfig:
    """Default defensive HTTP response headers configuration."""

    x_content_type_options: str | None = "nosniff"
    x_frame_options: str | None = "DENY"
    referrer_policy: str | None = "strict-origin-when-cross-origin"
    strict_transport_security: str | None = None
    content_security_policy: str | None = None


def security_headers_middleware(config: SecurityHeadersConfig) -> Middleware:
    """Return middleware injecting defensive security headers without overwriting."""
    defaults: list[tuple[str, str]] = []
    if config.x_content_type_options is not None:
        defaults.append(("x-content-type-options", config.x_content_type_options))
    if config.x_frame_options is not None:
        defaults.append(("x-frame-options", config.x_frame_options))
    if config.referrer_policy is not None:
        defaults.append(("referrer-policy", config.referrer_policy))
    if config.strict_transport_security is not None:
        defaults.append(("strict-transport-security", config.strict_transport_security))
    if config.content_security_policy is not None:
        defaults.append(("content-security-policy", config.content_security_policy))

    def wrapper(next_handler: HTTPHandler) -> HTTPHandler:
        async def middleware(scope: HTTPScope, receive: Receive, send: Send) -> None:
            if not defaults:
                await next_handler(scope, receive, send)
                return

            async def send_with_headers(message: dict[str, object]) -> None:
                if message.get("type") == "http.response.start":
                    raw_headers = cast("list[ASGIHeader]", message.get("headers", []))
                    resp_headers = MutableHeaders(raw_headers)
                    for name, val in defaults:
                        resp_headers.setdefault(name, val)
                    message = {**message, "headers": resp_headers.to_asgi()}
                await send(message)

            await next_handler(scope, receive, send_with_headers)

        return middleware

    return wrapper


def body_size_limit_middleware(max_bytes: int) -> Middleware:
    """Enforce a maximum request body size via Content-Length and ASGI chunk tracking."""
    if max_bytes < 1:
        raise ConfigurationError("max_bytes must be at least 1.")

    def wrapper(next_handler: HTTPHandler) -> HTTPHandler:
        async def middleware(scope: HTTPScope, receive: Receive, send: Send) -> None:
            raw_len_bytes: bytes | None = None
            has_transfer_encoding = False
            for h_name, h_val in scope.get("headers", ()):
                lower_name = h_name.lower()
                if lower_name == b"content-length" and raw_len_bytes is None:
                    raw_len_bytes = h_val
                elif lower_name == b"transfer-encoding":
                    has_transfer_encoding = True

            if raw_len_bytes is not None:
                try:
                    declared = int(raw_len_bytes)
                except ValueError as exc:
                    raise HTTPException(
                        400,
                        "Invalid Content-Length header.",
                        error_code="invalid_header",
                    ) from exc
                if declared > max_bytes:
                    raise HTTPException(
                        413,
                        "Request body exceeds maximum allowed size.",
                        error_code="payload_too_large",
                    )
            elif not has_transfer_encoding and scope["method"] in ("GET", "HEAD", "OPTIONS"):
                await next_handler(scope, receive, send)
                return

            seen_bytes = 0

            async def limited_receive() -> ASGIEvent:
                nonlocal seen_bytes
                event = await receive()
                if event.get("type") == "http.request":
                    chunk = event.get("body", b"")
                    if isinstance(chunk, bytes):
                        seen_bytes += len(chunk)
                        if seen_bytes > max_bytes:
                            raise HTTPException(
                                413,
                                "Request body exceeds maximum allowed size.",
                                error_code="payload_too_large",
                            )
                return event

            await next_handler(scope, limited_receive, send)

        return middleware

    return wrapper


def _empty_claims() -> Mapping[str, object]:
    return {}


@dataclass(frozen=True, slots=True)
class AuthIdentity:
    """Authenticated principal metadata attached for extension-point consumers."""

    subject: str
    scopes: frozenset[str] = frozenset()
    claims: Mapping[str, object] = field(default_factory=_empty_claims)


class AuthBackend(Protocol):
    """Protocol for custom authentication strategies."""

    async def authenticate(self, request: Request) -> AuthIdentity | None: ...


_current_auth_identity: ContextVar[AuthIdentity | None] = ContextVar(
    "shetab_auth_identity",
    default=None,
)


def get_auth_identity() -> AuthIdentity | None:
    """Return the active AuthIdentity for the current request task, if any."""
    return _current_auth_identity.get()


def require_auth(
    scopes: Sequence[str] = (),
    *,
    www_authenticate: str = "Bearer",
) -> AuthIdentity:
    """Verify an authenticated identity (and optional required scopes) is active."""
    identity = _current_auth_identity.get()
    if identity is None:
        raise HTTPException(
            401,
            "Authentication required.",
            headers={"WWW-Authenticate": www_authenticate},
            error_code="unauthorized",
        )
    missing = [scope for scope in scopes if scope not in identity.scopes]
    if missing:
        raise HTTPException(
            403,
            f"Missing required scope(s): {', '.join(missing)}.",
            error_code="forbidden",
        )
    return identity


def auth_middleware(backend: AuthBackend) -> Middleware:
    """Extension-point middleware resolving AuthIdentity per request via *backend*."""

    def wrapper(next_handler: HTTPHandler) -> HTTPHandler:
        async def middleware(scope: HTTPScope, receive: Receive, send: Send) -> None:
            request = Request(scope, receive)
            identity = await backend.authenticate(request)
            token = _current_auth_identity.set(identity)
            try:
                await next_handler(scope, receive, send)
            finally:
                _current_auth_identity.reset(token)

        return middleware

    return wrapper
