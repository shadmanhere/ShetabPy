"""Immutable compile-time metadata structures for routes and controllers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, cast

from shetabpy.core.asgi import HTTPHandler

HTTPMethod = Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"]
VALID_HTTP_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"})

RenderMode = Literal["json", "python", "template", "react", "ssg"]
VALID_RENDER_MODES: frozenset[str] = frozenset({"json", "python", "template", "react", "ssg"})
HTML_RENDER_MODES: frozenset[str] = frozenset({"python", "template", "react", "ssg"})

ROUTE_META_ATTR = "__shetab_meta__"
CONTROLLER_META_ATTR = "__shetab_controller_meta__"
VERSION_META_ATTR = "__shetab_version_meta__"
AUTH_META_ATTR = "__shetab_auth_meta__"
PUBLIC_META_ATTR = "__shetab_public_meta__"
MIDDLEWARE_META_ATTR = "__shetab_middleware_meta__"
CACHE_CONTROL_META_ATTR = "__shetab_cache_control_meta__"
RESPONSE_HEADER_META_ATTR = "__shetab_response_header_meta__"
SERVER_CACHE_META_ATTR = "__shetab_server_cache_meta__"
RATE_LIMIT_META_ATTR = "__shetab_rate_limit_meta__"
CSRF_META_ATTR = "__shetab_csrf_meta__"
CSRF_EXEMPT_META_ATTR = "__shetab_csrf_exempt_meta__"
LIFECYCLE_META_ATTR = "__shetab_lifecycle_meta__"
TX_META_ATTR = "__shetab_tx_meta__"


@dataclass(frozen=True, slots=True)
class VersionMetadata:
    """Immutable API version metadata attached by @Version onto a route or controller."""

    version: str


@dataclass(frozen=True, slots=True)
class AuthMetadata:
    """Immutable authorization metadata attached by @Authorize onto a route or controller."""

    scopes: tuple[str, ...] = ()
    www_authenticate: str = "Bearer"


@dataclass(frozen=True, slots=True)
class PublicMetadata:
    """Immutable marker attached by @Public to opt a route or controller out of auth."""


@dataclass(frozen=True, slots=True)
class MiddlewareMetadata:
    """Immutable middleware metadata attached by @UseMiddleware onto a route or controller."""

    middlewares: tuple[Callable[[HTTPHandler], HTTPHandler], ...] = ()


@dataclass(frozen=True, slots=True)
class CacheControlMetadata:
    """Immutable RFC 9111 Cache-Control header metadata attached by @CacheControl."""

    header_value: str
    header_bytes: bytes


@dataclass(frozen=True, slots=True)
class ResponseHeaderMetadata:
    """Immutable static response header metadata attached by @ResponseHeader."""

    headers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class ServerCacheMetadata:
    """Immutable server-side response/method caching metadata attached by @Cache."""

    ttl: int | None = None
    key: str | Callable[..., str] | None = None
    vary: tuple[str, ...] = ()
    namespace: str | None = None
    condition: Callable[..., bool] | None = None


def get_server_cache_metadata(obj: object) -> ServerCacheMetadata | None:
    """Return attached ServerCacheMetadata from *obj*, or None."""
    raw = getattr(obj, SERVER_CACHE_META_ATTR, None)
    return raw if isinstance(raw, ServerCacheMetadata) else None


@dataclass(frozen=True, slots=True)
class RateLimitMetadata:
    """Immutable rate-limiting rule metadata attached by @RateLimit."""

    requests: int
    window_seconds: int
    key: Literal["ip", "user"] | Callable[..., str] = "ip"
    scope_name: str | None = None


@dataclass(frozen=True, slots=True)
class CsrfMetadata:
    """Immutable marker attached by @Csrf to require CSRF validation."""


@dataclass(frozen=True, slots=True)
class CsrfExemptMetadata:
    """Immutable marker attached by @CsrfExempt to exempt a route or controller."""


def get_rate_limit_metadata(obj: object) -> tuple[RateLimitMetadata, ...]:
    """Return tuple of attached RateLimitMetadata rules from *obj*."""
    raw = getattr(obj, RATE_LIMIT_META_ATTR, None)
    if isinstance(raw, tuple):
        return tuple(
            item for item in cast("tuple[object, ...]", raw) if isinstance(item, RateLimitMetadata)
        )
    return ()


def get_csrf_metadata(obj: object) -> CsrfMetadata | None:
    """Return attached CsrfMetadata from *obj*, or None."""
    raw = getattr(obj, CSRF_META_ATTR, None)
    return raw if isinstance(raw, CsrfMetadata) else None


def is_csrf_exempt_target(obj: object) -> bool:
    """Return True if *obj* was decorated with @CsrfExempt."""
    return isinstance(getattr(obj, CSRF_EXEMPT_META_ATTR, None), CsrfExemptMetadata)


@dataclass(frozen=True, slots=True)
class LifecycleHookMetadata:
    """Immutable lifecycle hook metadata attached by @OnBoot or @OnShutdown."""

    phase: Literal["startup", "shutdown"]
    order: int = 0


def get_lifecycle_hook_metadata(obj: object) -> tuple[LifecycleHookMetadata, ...]:
    """Return tuple of attached LifecycleHookMetadata entries from *obj*."""
    raw = getattr(obj, LIFECYCLE_META_ATTR, None)
    if isinstance(raw, tuple):
        return tuple(
            item
            for item in cast("tuple[object, ...]", raw)
            if isinstance(item, LifecycleHookMetadata)
        )
    return ()


@dataclass(frozen=True, slots=True)
class TransactionalMetadata:
    """Immutable marker attached by @Transactional onto a route handler or @Service method."""


def get_transactional_metadata(obj: object) -> TransactionalMetadata | None:
    """Return attached TransactionalMetadata from *obj*, or None."""
    raw = getattr(obj, TX_META_ATTR, None)
    return raw if isinstance(raw, TransactionalMetadata) else None


def is_async_session_token(token: object) -> bool:
    """Return True if *token* is SQLAlchemy's AsyncSession type without importing sqlalchemy."""
    if not isinstance(token, type):
        return False
    return any(
        base.__name__ == "AsyncSession" and base.__module__.startswith("sqlalchemy.")
        for base in token.__mro__
    )


@dataclass(frozen=True, slots=True)
class ResponseSpec:
    """Immutable OpenAPI additional response specification for a status code."""

    status_code: int
    model: object | None = None
    description: str | None = None
    media_type: str = "application/json"


@dataclass(frozen=True, slots=True)
class RouteMetadata:
    """Immutable metadata attached by route decorators onto a handler function."""

    method: HTTPMethod
    path: str
    status_code: int = 200
    name: str | None = None
    tags: tuple[str, ...] = ()
    summary: str | None = None
    description: str | None = None
    deprecated: bool = False
    render: RenderMode | None = None
    static_paths: Callable[..., object] | None = None
    version: str | None = None
    include_in_schema: bool | None = None
    responses: tuple[ResponseSpec, ...] = ()
    middlewares: tuple[Callable[[HTTPHandler], HTTPHandler], ...] = ()


@dataclass(frozen=True, slots=True)
class ControllerMetadata:
    """Immutable metadata attached by @Controller onto a controller class."""

    prefix: str = ""
    tags: tuple[str, ...] = ()
    version: str | None = None
    include_in_schema: bool | None = None
    responses: tuple[ResponseSpec, ...] = ()
    middlewares: tuple[Callable[[HTTPHandler], HTTPHandler], ...] = ()


@dataclass(frozen=True, slots=True)
class ParamSpec:
    """Validated parameter binding specification for a compiled route."""

    name: str
    kind: Literal["path", "query", "body", "di", "request", "header", "cookie", "form", "file"]
    annotation: object
    required: bool
    has_default: bool = False
    default: object = None
    alias: str | None = None
    is_multi: bool = False
    max_bytes: int | None = None
    allowed_types: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RouteDefinition:
    """Fully validated, immutable route definition produced during compilation."""

    method: HTTPMethod
    path: str
    normalized_path: str
    structural_key: str
    handler: Callable[..., object]
    handler_module: str
    handler_qualname: str
    is_async: bool
    status_code: int
    name: str
    tags: tuple[str, ...]
    summary: str | None
    description: str | None
    deprecated: bool
    path_params: tuple[ParamSpec, ...]
    query_params: tuple[ParamSpec, ...]
    body_param: ParamSpec | None
    return_annotation: object
    di_params: tuple[ParamSpec, ...] = ()
    controller_di_params: tuple[ParamSpec, ...] = ()
    request_param: ParamSpec | None = None
    header_params: tuple[ParamSpec, ...] = ()
    cookie_params: tuple[ParamSpec, ...] = ()
    form_param: ParamSpec | None = None
    form_fields: tuple[ParamSpec, ...] = ()
    file_params: tuple[ParamSpec, ...] = ()
    controller_cls: type[object] | None = None
    router_module: str | None = None
    router_name: str | None = None
    router_entry_index: int | None = None
    source_file: str | None = None
    render_mode: RenderMode | None = None
    static_paths: Callable[..., object] | None = None
    version: str | None = None
    include_in_schema: bool = True
    responses: tuple[ResponseSpec, ...] = ()
    auth: AuthMetadata | None = None
    is_public: bool = False
    middlewares: tuple[Callable[[HTTPHandler], HTTPHandler], ...] = ()
    cache_control: CacheControlMetadata | None = None
    response_headers: tuple[tuple[bytes, bytes], ...] = ()
    server_cache: ServerCacheMetadata | None = None
    rate_limits: tuple[RateLimitMetadata, ...] = ()
    csrf_required: bool | None = None
    transactional: bool = False
    transactional_session_param: str | None = None
    transactional_session_source: Literal["handler", "controller"] | None = None
