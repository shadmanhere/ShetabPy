"""Immutable compile-time metadata structures for routes and controllers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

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
    kind: Literal["path", "query", "body", "di", "request", "header", "cookie", "form"]
    annotation: object
    required: bool
    has_default: bool = False
    default: object = None
    alias: str | None = None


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
