"""Core security middlewares (CORS, security headers, size limits) and auth hooks."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Protocol, cast, overload

from shetabpy.core.asgi import ASGIEvent, ASGIHeader, HTTPHandler, HTTPScope, Receive, Send
from shetabpy.core.metadata import (
    AUTH_META_ATTR,
    PUBLIC_META_ATTR,
    AuthMetadata,
    PublicMetadata,
)
from shetabpy.exceptions import ConfigurationError, HTTPException, RouteValidationError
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


class AuthDecorator(Protocol):
    """Protocol preserving the decorated route or controller's exact static type."""

    def __call__[TTarget: Callable[..., object]](self, target: TTarget) -> TTarget: ...


def _normalize_auth_scopes(scopes: Sequence[str]) -> tuple[str, ...]:
    raw_scopes = cast("object", scopes)
    if isinstance(raw_scopes, (str, bytes)) or not isinstance(raw_scopes, Sequence):
        raise RouteValidationError(
            f"Authorize scopes must be a sequence of strings, got {scopes!r}."
        )
    cleaned: list[str] = []
    for item in cast("Sequence[object]", raw_scopes):
        if not isinstance(item, str) or not item.strip():
            raise RouteValidationError(
                f"Invalid authorization scope {item!r}. Expected a non-empty string."
            )
        normalized = item.strip()
        if normalized not in cleaned:
            cleaned.append(normalized)
    return tuple(cleaned)


def _validate_www_authenticate(value: str) -> str:
    raw_val = cast("object", value)
    if not isinstance(raw_val, str) or not raw_val.strip():
        raise RouteValidationError("www_authenticate must be a non-empty string.")
    if "\r" in raw_val or "\n" in raw_val or "\x00" in raw_val:
        raise RouteValidationError("Invalid control character in www_authenticate.")
    return raw_val.strip()


@overload
def Authorize[TTarget: Callable[..., object]](target: TTarget, /) -> TTarget: ...


@overload
def Authorize(
    target_or_scopes: Sequence[str] | None = None,
    /,
    *,
    scopes: Sequence[str] = (),
    www_authenticate: str | None = None,
) -> AuthDecorator: ...


def Authorize(
    target_or_scopes: Callable[..., object] | Sequence[str] | None = None,
    /,
    *,
    scopes: Sequence[str] = (),
    www_authenticate: str | None = None,
) -> Callable[..., object] | AuthDecorator:
    """Attach declarative AuthMetadata to a route handler or @Controller class."""
    validated_www = (
        _validate_www_authenticate(www_authenticate) if www_authenticate is not None else None
    )
    raw_arg = cast("object", target_or_scopes)

    def _make_decorator(
        resolved_scopes: tuple[str, ...],
    ) -> AuthDecorator:
        def decorator[TTarget: Callable[..., object]](target: TTarget) -> TTarget:
            existing = get_auth_metadata(target)
            merged_scopes = (
                tuple(dict.fromkeys((*resolved_scopes, *existing.scopes)))
                if existing is not None
                else resolved_scopes
            )
            effective_www = (
                validated_www
                if validated_www is not None
                else (existing.www_authenticate if existing is not None else "Bearer")
            )
            setattr(
                target,
                AUTH_META_ATTR,
                AuthMetadata(scopes=merged_scopes, www_authenticate=effective_www),
            )
            return target

        return decorator

    if raw_arg is None:
        return _make_decorator(_normalize_auth_scopes(scopes))
    if isinstance(raw_arg, Sequence) and not isinstance(raw_arg, (str, bytes)):
        if scopes:
            raise RouteValidationError(
                "Pass authorization scopes either positionally or via `scopes=`, not both."
            )
        return _make_decorator(_normalize_auth_scopes(cast("Sequence[str]", raw_arg)))
    if callable(raw_arg):
        if scopes:
            raise RouteValidationError(
                "Unexpected `scopes=` when @Authorize is applied directly without parentheses."
            )
        return _make_decorator(())(raw_arg)
    raise RouteValidationError(
        f"Invalid @Authorize argument {target_or_scopes!r}. "
        "Expected a target callable/class or a sequence of scope strings."
    )


@overload
def Public[TTarget: Callable[..., object]](target: TTarget, /) -> TTarget: ...


@overload
def Public(target: None = None, /) -> AuthDecorator: ...


def Public(
    target: Callable[..., object] | None = None,
    /,
) -> Callable[..., object] | AuthDecorator:
    """Mark a route handler or @Controller class as explicitly public (no auth required)."""
    meta = PublicMetadata()

    def decorator[TTarget: Callable[..., object]](item: TTarget) -> TTarget:
        setattr(item, PUBLIC_META_ATTR, meta)
        return item

    if target is not None:
        return decorator(target)
    return decorator


def get_auth_metadata(obj: object) -> AuthMetadata | None:
    """Return attached AuthMetadata from *obj*, or None."""
    raw = getattr(obj, AUTH_META_ATTR, None)
    return raw if isinstance(raw, AuthMetadata) else None


def is_public_target(obj: object) -> bool:
    """Return True if *obj* was decorated with @Public."""
    return isinstance(getattr(obj, PUBLIC_META_ATTR, None), PublicMetadata)


def merge_auth_metadata(
    parent: AuthMetadata | None,
    child: AuthMetadata | None,
) -> AuthMetadata | None:
    """Merge controller/router auth metadata with route auth metadata."""
    if parent is None:
        return child
    if child is None:
        return parent
    merged_scopes = tuple(dict.fromkeys((*parent.scopes, *child.scopes)))
    return AuthMetadata(scopes=merged_scopes, www_authenticate=child.www_authenticate)
