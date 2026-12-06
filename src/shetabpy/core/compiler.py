"""AOT route compiler: in-memory dispatch compilation and Python codegen."""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Awaitable, Callable, Iterable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from types import NoneType, UnionType
from typing import TYPE_CHECKING, Union, cast, get_args, get_origin
from urllib.parse import parse_qs
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from shetabpy.config import ShetabConfig
from shetabpy.core.asgi import (
    ASGIHeader,
    HTTPHandler,
    HTTPScope,
    Receive,
    Send,
    send_html_bytes,
    send_json_bytes,
)
from shetabpy.core.context import set_active_render_mode
from shetabpy.core.discovery import (
    AppBuildSettings,
    DiscoveryResult,
    discover_from_modules,
    load_pyproject_images_config,
    load_pyproject_react_config,
    load_pyproject_templates_config,
)
from shetabpy.core.lifecycle import LifecycleHook, sort_lifecycle_hooks
from shetabpy.core.metadata import (
    HTML_RENDER_MODES,
    AuthMetadata,
    ParamSpec,
    RateLimitMetadata,
    RenderMode,
    RouteDefinition,
    ServerCacheMetadata,
    get_rate_limit_metadata,
    get_server_cache_metadata,
    get_transactional_metadata,
)
from shetabpy.di.container import UNSET, DIContainer
from shetabpy.di.providers import token_label
from shetabpy.di.resolver import DependencyGraph
from shetabpy.di.scopes import Scope
from shetabpy.exceptions import (
    ClientDisconnect,
    CompilationError,
    ConfigurationError,
    FieldError,
    HTTPException,
    validation_http_exception,
)
from shetabpy.http.headers import Headers, parse_cookies
from shetabpy.http.middleware import Middleware, build_middleware_chain, get_middleware_metadata
from shetabpy.http.multipart import MultipartFormData, bind_file_param, parse_multipart_stream
from shetabpy.http.request import Request
from shetabpy.http.response import Response
from shetabpy.http.security import require_auth
from shetabpy.rendering.html import SafeHTML, dispatch_python_html_result
from shetabpy.rendering.images import (
    ImageConfig,
    ImageManifest,
    ImageOptimizerResponder,
    build_image_manifest,
)
from shetabpy.rendering.react.bundler import (
    FrontendBundler,
    ViteBundler,
    extract_static_react_references,
    validate_react_references,
)
from shetabpy.rendering.react.routing import (
    FileRoutingManifest,
    build_file_route_handlers,
    discover_file_routes,
    filter_unshadowed_file_routes,
    get_file_route_marker,
)
from shetabpy.rendering.react.ssg import SSGPageRecord, generate_static_pages
from shetabpy.rendering.react.types import ReactConfig
from shetabpy.rendering.registry import RenderRegistry
from shetabpy.rendering.static import StaticFileResponder, StaticMount
from shetabpy.rendering.templates.compiler import (
    extract_static_template_references,
    precompile_templates,
    validate_template_references,
)
from shetabpy.rendering.templates.engine import TemplateConfig
from shetabpy.rendering.types import RenderEngine, RenderResult
from shetabpy.routing.decorators import get_controller_metadata, get_route_metadata
from shetabpy.routing.matching import RouteMatcher
from shetabpy.routing.registry import RouteRegistry
from shetabpy.routing.router import Router
from shetabpy.typescript.generator import render_typescript_definitions
from shetabpy.typescript.schemas import render_openapi_json

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from shetabpy.cache import CacheBackend, CacheConfig
    from shetabpy.http.csrf import CSRFConfig
    from shetabpy.http.rate_limit import RateLimitBackend, RateLimitConfig
    from shetabpy.storage import StorageBackend, StorageConfig

_TRUE_VALUES: frozenset[str] = frozenset({"1", "true", "t", "yes", "y", "on"})
_FALSE_VALUES: frozenset[str] = frozenset({"0", "false", "f", "no", "n", "off"})
_EMPTY_PATH_PARAMS: dict[str, str] = {}

_CompiledDispatchFn = Callable[[HTTPScope, Receive, Send, dict[str, str]], Awaitable[None]]

_current_route_path_params: ContextVar[dict[str, str] | None] = ContextVar(
    "shetab_route_path_params",
    default=None,
)


def wrap_route_handler_with_middlewares(
    route_handler: _CompiledDispatchFn,
    middlewares: Sequence[Middleware],
    *,
    render_mode: RenderMode | None = None,
    set_render_mode: bool = False,
) -> _CompiledDispatchFn:
    """Pre-compose route/controller ASGI middlewares once at compile time."""
    if not middlewares:
        return route_handler

    async def _inner_asgi(scope: HTTPScope, receive: Receive, send: Send) -> None:
        params = _current_route_path_params.get()
        await route_handler(scope, receive, send, params if params is not None else {})

    wrapped_asgi = build_middleware_chain(_inner_asgi, middlewares)

    async def _dispatched(
        scope: HTTPScope,
        receive: Receive,
        send: Send,
        path_params: dict[str, str],
    ) -> None:
        if set_render_mode:
            set_active_render_mode(render_mode)
        token = _current_route_path_params.set(path_params)
        try:
            await wrapped_asgi(scope, receive, send)
        finally:
            _current_route_path_params.reset(token)

    return _dispatched


def resolve_route_middlewares_from_targets(
    target: Callable[..., object],
    *,
    is_controller: bool = False,
    method_name: str | None = None,
    route_method: str | None = None,
    route_path: str | None = None,
) -> tuple[Middleware, ...]:
    """Resolve compile-time route/controller middlewares from imported targets."""
    resolved: list[Middleware] = []
    raw_handler = target
    if is_controller:
        resolved.extend(get_middleware_metadata(target))
        ctrl_meta = get_controller_metadata(target)
        if ctrl_meta is not None:
            resolved.extend(ctrl_meta.middlewares)
        if method_name is not None:
            raw_handler = cast("Callable[..., object]", target.__dict__[method_name])
    resolved.extend(get_middleware_metadata(raw_handler))
    metas = get_route_metadata(raw_handler)
    if route_method is not None and route_path is not None:
        for meta in metas:
            if meta.method == route_method and meta.path == route_path:
                resolved.extend(meta.middlewares)
                break
    elif metas:
        resolved.extend(metas[0].middlewares)
    return tuple(resolved)


def wrap_send_with_default_headers(
    send: Send,
    default_headers: tuple[ASGIHeader, ...],
) -> Send:
    """Wrap an ASGI Send callable to apply default response headers (handler headers win)."""
    if not default_headers:
        return send

    async def _wrapped_send(message: dict[str, object]) -> None:
        if message.get("type") == "http.response.start":
            raw_headers = message.get("headers")
            existing: list[ASGIHeader] = (
                list(cast("Iterable[ASGIHeader]", raw_headers)) if raw_headers is not None else []
            )
            present_names = {k.lower() for k, _ in existing}
            missing = [(k, v) for k, v in default_headers if k.lower() not in present_names]
            if missing:
                updated = dict(message)
                updated["headers"] = [*existing, *missing]
                await send(updated)
                return
        await send(message)

    return _wrapped_send


def wrap_route_handler_with_auth(
    route_handler: _CompiledDispatchFn,
    scopes: tuple[str, ...],
    *,
    www_authenticate: str = "Bearer",
    render_mode: RenderMode | None = None,
    set_render_mode: bool = False,
) -> _CompiledDispatchFn:
    """Enforce route authorization before entering response cache or inner dispatch."""

    async def _auth_wrapped(
        scope: HTTPScope,
        receive: Receive,
        send: Send,
        path_params: dict[str, str],
    ) -> None:
        if set_render_mode:
            set_active_render_mode(render_mode)
        require_auth(scopes, www_authenticate=www_authenticate)
        await route_handler(scope, receive, send, path_params)

    return _auth_wrapped


def resolve_server_cache_metadata_from_target(
    target: object,
    *,
    is_controller: bool = False,
    method_name: str | None = None,
) -> ServerCacheMetadata:
    """Resolve compile-time ServerCacheMetadata from an imported AOT handler or controller."""
    raw_handler = target
    if is_controller and method_name is not None:
        raw_handler = cast("type[object]", target).__dict__[method_name]
    meta = get_server_cache_metadata(raw_handler)
    if meta is None:
        raise CompilationError(f"Expected @Cache metadata on AOT target {raw_handler!r}.")
    return meta


def resolve_rate_limit_metadata_from_target(
    target: object,
    *,
    is_controller: bool = False,
    method_name: str | None = None,
) -> tuple[RateLimitMetadata, ...]:
    """Resolve compile-time RateLimitMetadata from an imported AOT handler or controller."""
    raw_handler = target
    if is_controller:
        ctrl_rules = get_rate_limit_metadata(target)
        if method_name is not None:
            raw_handler = cast("type[object]", target).__dict__[method_name]
        method_rules = get_rate_limit_metadata(raw_handler)
        resolved = method_rules if method_rules else ctrl_rules
    else:
        resolved = get_rate_limit_metadata(raw_handler)
    if not resolved:
        raise CompilationError(f"Expected @RateLimit metadata on AOT target {raw_handler!r}.")
    return resolved


def coerce_bool(raw: str, param_name: str, *, location: str = "param") -> bool:
    """Parse a boolean query or path string strictly."""
    normalized = raw.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    msg = f"Invalid boolean value {raw!r} for parameter {param_name!r}."
    raise HTTPException(
        422,
        msg,
        error_code="validation_error",
        errors=(FieldError(loc=(location, param_name), message=msg, type="bool_parsing"),),
    )


def coerce_scalar(
    raw: str,
    target_type: object,
    param_name: str,
    *,
    location: str = "param",
) -> object:
    """Coerce a raw string parameter into its target scalar type."""
    if target_type is str:
        return raw
    if target_type is bool:
        return coerce_bool(raw, param_name, location=location)
    if target_type is int:
        try:
            return int(raw)
        except ValueError as exc:
            msg = f"Invalid integer value {raw!r} for parameter {param_name!r}."
            raise HTTPException(
                422,
                msg,
                error_code="validation_error",
                errors=(FieldError(loc=(location, param_name), message=msg, type="int_parsing"),),
            ) from exc
    if target_type is float:
        try:
            return float(raw)
        except ValueError as exc:
            msg = f"Invalid float value {raw!r} for parameter {param_name!r}."
            raise HTTPException(
                422,
                msg,
                error_code="validation_error",
                errors=(FieldError(loc=(location, param_name), message=msg, type="float_parsing"),),
            ) from exc
    if target_type is UUID:
        try:
            return UUID(raw)
        except ValueError as exc:
            msg = f"Invalid UUID value {raw!r} for parameter {param_name!r}."
            raise HTTPException(
                422,
                msg,
                error_code="validation_error",
                errors=(FieldError(loc=(location, param_name), message=msg, type="uuid_parsing"),),
            ) from exc
    msg = f"Unsupported parameter type for {param_name!r}."
    raise HTTPException(
        422,
        msg,
        error_code="validation_error",
        errors=(FieldError(loc=(location, param_name), message=msg, type="unsupported_type"),),
    )


def parse_query_params(scope: HTTPScope) -> dict[str, list[str]]:
    """Decode ASGI query_string bytes into a multi-value mapping."""
    raw_qs = scope.get("query_string", b"")
    if not raw_qs:
        return {}
    return parse_qs(raw_qs.decode("latin-1"), keep_blank_values=True)


def parse_header_map(scope: HTTPScope) -> Headers:
    """Build a case-insensitive Headers view over an ASGI HTTPScope."""
    return Headers(scope.get("headers", ()))


def parse_cookie_map(scope: HTTPScope) -> dict[str, str]:
    """Parse cookies from an ASGI HTTPScope."""
    return parse_cookies(parse_header_map(scope).get("cookie"))


async def read_form_body(
    scope: HTTPScope,
    receive: Receive,
    *,
    max_bytes: int = 1_048_576,
) -> dict[str, str]:
    """Read and parse a URL-encoded form body using Request."""
    return await Request(scope, receive, max_body_bytes=max_bytes).form()


async def parse_route_multipart(
    scope: HTTPScope,
    receive: Receive,
    *,
    max_body_bytes: int = 1_048_576,
    allow_urlencoded: bool = False,
) -> MultipartFormData:
    """Parse multipart/form-data (or urlencoded fallback when all file params are optional)."""
    content_type = parse_header_map(scope).get("content-type", "")
    media_type = content_type.split(";", 1)[0].strip().lower()
    if allow_urlencoded and media_type == "application/x-www-form-urlencoded":
        fields = await Request(scope, receive, max_body_bytes=max_body_bytes).form_multi()
        return MultipartFormData(fields=fields, files={})
    return await parse_multipart_stream(
        content_type,
        receive,
        max_body_bytes=max_body_bytes,
    )


async def read_request_body(receive: Receive, *, max_bytes: int = 1_048_576) -> bytes:
    """Read an ASGI HTTP request body while enforcing *max_bytes*."""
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


def _populate_registry(
    registry: RouteRegistry,
    *,
    functions: Sequence[Callable[..., object]] = (),
    controllers: Sequence[type[object]] = (),
    routers: Sequence[Router] = (),
    discovered: DiscoveryResult | None = None,
    freeze: bool = True,
) -> None:
    all_functions: list[Callable[..., object]] = list(functions)
    all_controllers: list[type[object]] = list(controllers)
    all_routers: list[Router] = list(routers)

    if discovered is not None:
        all_functions.extend(discovered.functions)
        all_controllers.extend(discovered.controllers)
        all_routers.extend(discovered.routers)

    router_origin_map: dict[int, tuple[str, str]] = (
        {r_id: (r_mod, r_name) for r_id, r_mod, r_name in discovered.router_origins}
        if discovered is not None
        else {}
    )
    for func in all_functions:
        registry.add_function(func)
    for controller_cls in all_controllers:
        registry.add_controller(controller_cls)
    for router in all_routers:
        r_mod, r_name = router_origin_map.get(id(router), (None, None))
        registry.add_router(router, router_module=r_mod, router_name=r_name)
    if freeze:
        registry.freeze()


def build_registry(
    *,
    scan: Sequence[str] = (),
    functions: Sequence[Callable[..., object]] = (),
    controllers: Sequence[type[object]] = (),
    routers: Sequence[Router] = (),
) -> RouteRegistry:
    """Discover, validate, and freeze a RouteRegistry from all provided inputs."""
    registry = RouteRegistry()
    discovered = discover_from_modules(scan) if scan else None
    _populate_registry(
        registry,
        functions=functions,
        controllers=controllers,
        routers=routers,
        discovered=discovered,
    )
    return registry


def build_di_graph(
    registry: RouteRegistry,
    *,
    scan: Sequence[str] = (),
    services: Sequence[type[object]] = (),
    providers: Sequence[Callable[..., object]] = (),
    config: ShetabConfig | None = None,
    cache_config: CacheConfig | None = None,
    cache_backend: CacheBackend | None = None,
    rate_limit_config: RateLimitConfig | None = None,
    rate_limit_backend: RateLimitBackend | None = None,
    storage_config: StorageConfig | None = None,
    storage_backend: StorageBackend | None = None,
    existing_graph: DependencyGraph | None = None,
    discovered: DiscoveryResult | None = None,
) -> DependencyGraph:
    """Discover, register, and validate the DependencyGraph for *registry*."""
    from shetabpy.cache import CacheBackend, CacheConfig, create_cache_backend
    from shetabpy.http.rate_limit import (
        RateLimitBackend,
        RateLimitConfig,
        create_rate_limit_backend,
    )
    from shetabpy.storage import StorageBackend, StorageConfig, create_storage_backend

    graph = existing_graph if existing_graph is not None else DependencyGraph()
    resolved_config = config if config is not None else ShetabConfig()
    if graph.get(ShetabConfig) is None:
        graph.add_instance(ShetabConfig, resolved_config, replace=True)
    resolved_cache_cfg = cache_config if cache_config is not None else CacheConfig()
    if graph.get(CacheConfig) is None:
        graph.add_instance(CacheConfig, resolved_cache_cfg, replace=True)
    resolved_cache_backend = cache_backend
    if graph.get(CacheBackend) is None:
        if resolved_cache_backend is None:
            resolved_cache_backend = create_cache_backend(resolved_cache_cfg)
        graph.add_instance(CacheBackend, resolved_cache_backend, replace=True)
    else:
        existing_cb_spec = graph.get(CacheBackend)
        if (
            resolved_cache_backend is None
            and existing_cb_spec is not None
            and existing_cb_spec.kind == "instance"
        ):
            resolved_cache_backend = cast("CacheBackend", existing_cb_spec.target)

    resolved_rl_cfg = rate_limit_config if rate_limit_config is not None else RateLimitConfig()
    if graph.get(RateLimitConfig) is None:
        graph.add_instance(RateLimitConfig, resolved_rl_cfg, replace=True)
    if graph.get(RateLimitBackend) is None:
        resolved_rl_backend = (
            rate_limit_backend
            if rate_limit_backend is not None
            else create_rate_limit_backend(
                resolved_rl_cfg,
                cache_backend=resolved_cache_backend,
            )
        )
        graph.add_instance(RateLimitBackend, resolved_rl_backend, replace=True)

    resolved_storage_cfg = storage_config if storage_config is not None else StorageConfig()
    if graph.get(StorageConfig) is None:
        graph.add_instance(StorageConfig, resolved_storage_cfg, replace=True)
    if graph.get(StorageBackend) is None:
        resolved_storage_backend = (
            storage_backend
            if storage_backend is not None
            else create_storage_backend(resolved_storage_cfg)
        )
        graph.add_instance(StorageBackend, resolved_storage_backend, replace=True)

    scan_result = (
        discovered if discovered is not None else (discover_from_modules(scan) if scan else None)
    )

    all_services: list[type[object]] = list(services)
    all_providers: list[Callable[..., object]] = list(providers)
    if scan_result is not None:
        all_services.extend(scan_result.services)
        all_providers.extend(scan_result.providers)

    seen_tokens: set[int] = set()
    for service_cls in all_services:
        if id(service_cls) not in seen_tokens:
            seen_tokens.add(id(service_cls))
            graph.add_service(service_cls)
    for provider_fn in all_providers:
        if id(provider_fn) not in seen_tokens:
            seen_tokens.add(id(provider_fn))
            graph.add_provider(provider_fn)

    required_tokens: list[object] = []
    for route_def in registry.routes:
        for param in route_def.di_params:
            required_tokens.append(param.annotation)
        for param in route_def.controller_di_params:
            required_tokens.append(param.annotation)

    graph.validate(required_tokens=required_tokens)
    return graph


@dataclass(frozen=True, slots=True)
class ApplicationBundle:
    """Single-pass build output containing registry, DI graph, and optional app settings."""

    registry: RouteRegistry
    di_graph: DependencyGraph
    app_settings: AppBuildSettings | None = None
    startup_hooks: tuple[LifecycleHook, ...] = ()
    shutdown_hooks: tuple[LifecycleHook, ...] = ()


def build_application_bundle(
    *,
    scan: Sequence[str] = (),
    functions: Sequence[Callable[..., object]] = (),
    controllers: Sequence[type[object]] = (),
    routers: Sequence[Router] = (),
    services: Sequence[type[object]] = (),
    providers: Sequence[Callable[..., object]] = (),
    config: ShetabConfig | None = None,
    react_config: ReactConfig | None = None,
    cache_config: CacheConfig | None = None,
    cache_backend: CacheBackend | None = None,
    rate_limit_config: RateLimitConfig | None = None,
    rate_limit_backend: RateLimitBackend | None = None,
    storage_config: StorageConfig | None = None,
    storage_backend: StorageBackend | None = None,
) -> ApplicationBundle:
    """Discover routes, DI graph, and app-level HTTP/security settings in one pass."""
    discovered = discover_from_modules(scan) if scan else None
    registry = RouteRegistry()
    _populate_registry(
        registry,
        functions=functions,
        controllers=controllers,
        routers=routers,
        discovered=discovered,
        freeze=False,
    )
    app_settings = discovered.app_settings if discovered is not None else None
    effective_react = (
        react_config
        or (app_settings.react if app_settings is not None else None)
        or load_pyproject_react_config()
    )
    if effective_react is not None and effective_react.file_routing:
        file_manifest = discover_file_routes(
            effective_react.pages_dir,
            route_prefix=effective_react.route_prefix,
        )
        unshadowed = filter_unshadowed_file_routes(file_manifest, registry.routes)
        if unshadowed:
            _populate_registry(
                registry,
                functions=build_file_route_handlers(unshadowed),
                freeze=False,
            )
    registry.freeze()

    di_graph = build_di_graph(
        registry,
        services=services,
        providers=providers,
        config=config,
        cache_config=cache_config,
        cache_backend=cache_backend,
        rate_limit_config=rate_limit_config,
        rate_limit_backend=rate_limit_backend,
        storage_config=storage_config,
        storage_backend=storage_backend,
        discovered=discovered,
    )
    return ApplicationBundle(
        registry=registry,
        di_graph=di_graph,
        app_settings=app_settings,
        startup_hooks=discovered.startup_hooks if discovered is not None else (),
        shutdown_hooks=discovered.shutdown_hooks if discovered is not None else (),
    )


def build_application_components(
    *,
    scan: Sequence[str] = (),
    functions: Sequence[Callable[..., object]] = (),
    controllers: Sequence[type[object]] = (),
    routers: Sequence[Router] = (),
    services: Sequence[type[object]] = (),
    providers: Sequence[Callable[..., object]] = (),
    config: ShetabConfig | None = None,
    react_config: ReactConfig | None = None,
    cache_config: CacheConfig | None = None,
    cache_backend: CacheBackend | None = None,
    rate_limit_config: RateLimitConfig | None = None,
    rate_limit_backend: RateLimitBackend | None = None,
    storage_config: StorageConfig | None = None,
    storage_backend: StorageBackend | None = None,
) -> tuple[RouteRegistry, DependencyGraph]:
    """Perform single-pass discovery and build validated RouteRegistry + DependencyGraph."""
    bundle = build_application_bundle(
        scan=scan,
        functions=functions,
        controllers=controllers,
        routers=routers,
        services=services,
        providers=providers,
        config=config,
        react_config=react_config,
        cache_config=cache_config,
        cache_backend=cache_backend,
        rate_limit_config=rate_limit_config,
        rate_limit_backend=rate_limit_backend,
        storage_config=storage_config,
        storage_backend=storage_backend,
    )
    return (bundle.registry, bundle.di_graph)


@dataclass(frozen=True, slots=True)
class CompiledApplication:
    """In-memory compiled route registry, matcher, and ASGI HTTP handler."""

    registry: RouteRegistry
    matcher: RouteMatcher[_CompiledDispatchFn]
    http_handler: HTTPHandler


def _unwrap_annotated_type(annotation: object) -> object:
    current = annotation
    while get_origin(current) is not None and str(get_origin(current)) == "typing.Annotated":
        args = get_args(current)
        if not args:
            break
        current = args[0]
    return current


def _is_response_type(annotation: object) -> bool:
    unwrapped = _unwrap_annotated_type(annotation)
    if isinstance(unwrapped, type) and issubclass(unwrapped, Response):
        return True
    origin = get_origin(unwrapped)
    if origin in (Union, UnionType):
        args = get_args(unwrapped)
        return bool(args) and all(_is_response_type(arg) for arg in args)
    return False


def _is_safe_html_type(annotation: object) -> bool:
    unwrapped = _unwrap_annotated_type(annotation)
    return isinstance(unwrapped, type) and issubclass(unwrapped, SafeHTML)


def _is_render_return_type(annotation: object) -> bool:
    unwrapped = _unwrap_annotated_type(annotation)
    if isinstance(unwrapped, type) and issubclass(unwrapped, (Response, SafeHTML, RenderResult)):
        return True
    origin = get_origin(unwrapped)
    if origin in (Union, UnionType):
        args = get_args(unwrapped)
        return bool(args) and all(_is_render_return_type(arg) for arg in args)
    return False


def _build_specialized_route_handler(
    route_def: RouteDefinition,
    *,
    container: DIContainer | None = None,
    max_body_bytes: int,
    render_registry: RenderRegistry | None = None,
    require_auth_by_default: bool = False,
    cache_config: CacheConfig | None = None,
    cache_backend: CacheBackend | None = None,
    rate_limit_config: RateLimitConfig | None = None,
    rate_limit_backend: RateLimitBackend | None = None,
    csrf_config: CSRFConfig | None = None,
) -> _CompiledDispatchFn:
    has_route_di = bool(route_def.di_params)
    has_ctrl_di = bool(route_def.controller_di_params)
    needs_di = has_route_di or has_ctrl_di

    if needs_di and container is None:
        raise CompilationError(
            f"Route {route_def.method} {route_def.normalized_path!r} uses DI, "
            "but no DIContainer was provided to the compiler."
        )

    default_render_mode: RenderMode | None = (
        render_registry.default_mode if render_registry is not None else None
    )
    effective_mode: RenderMode | None = (
        route_def.render_mode if route_def.render_mode is not None else default_render_mode
    )
    render_engine: RenderEngine | None = None
    use_builtin_python = False
    if effective_mode in HTML_RENDER_MODES:
        assert effective_mode is not None
        active_registry = render_registry if render_registry is not None else RenderRegistry()
        render_engine = active_registry.require(effective_mode)
        use_builtin_python = (
            effective_mode == "python" and active_registry.is_builtin_python_renderer()
        )
    needs_render_mode_ctx = (effective_mode in HTML_RENDER_MODES) or (
        effective_mode == "json" and default_render_mode in HTML_RENDER_MODES
    )
    effective_auth = (
        route_def.auth
        if route_def.auth is not None
        else (AuthMetadata() if require_auth_by_default and not route_def.is_public else None)
    )
    default_headers = route_def.response_headers
    server_cache_meta = route_def.server_cache
    rate_limits_meta = route_def.rate_limits
    effective_csrf_cfg: CSRFConfig | None
    if route_def.csrf_required is False:
        effective_csrf_cfg = None
    elif route_def.csrf_required is True:
        if csrf_config is not None:
            effective_csrf_cfg = csrf_config
        else:
            from shetabpy.http.csrf import CSRFConfig as _RuntimeCSRFConfig

            effective_csrf_cfg = _RuntimeCSRFConfig()
    else:
        effective_csrf_cfg = csrf_config

    needs_outer_auth = effective_auth is not None and (
        server_cache_meta is not None or bool(rate_limits_meta) or effective_csrf_cfg is not None
    )

    def _finalize_dispatch(inner: _CompiledDispatchFn) -> _CompiledDispatchFn:
        wrapped: _CompiledDispatchFn = inner
        if server_cache_meta is not None:
            from shetabpy.cache import (
                CacheBackend,
                CacheConfig,
                create_cache_backend,
                wrap_route_handler_with_cache,
            )

            active_cache_cfg = cache_config
            if active_cache_cfg is None and container is not None:
                cfg_spec = container.graph.get(CacheConfig)
                if cfg_spec is not None and cfg_spec.kind == "instance":
                    active_cache_cfg = cast("CacheConfig", cfg_spec.target)
            if active_cache_cfg is None:
                active_cache_cfg = CacheConfig()

            active_cache_backend = cache_backend
            if active_cache_backend is None and container is not None:
                backend_spec = container.graph.get(CacheBackend)
                if backend_spec is not None and backend_spec.kind == "instance":
                    active_cache_backend = cast("CacheBackend", backend_spec.target)
            if active_cache_backend is None:
                active_cache_backend = create_cache_backend(active_cache_cfg)

            wrapped = wrap_route_handler_with_cache(
                wrapped,
                server_cache_meta,
                active_cache_backend,
                active_cache_cfg,
                default_namespace=f"{route_def.handler_module}.{route_def.handler_qualname}",
            )
        if effective_csrf_cfg is not None:
            from shetabpy.http.csrf import wrap_route_handler_with_csrf

            wrapped = wrap_route_handler_with_csrf(
                wrapped,
                effective_csrf_cfg,
                max_body_bytes=max_body_bytes,
                render_mode=effective_mode,
                set_render_mode=needs_render_mode_ctx,
            )
        if rate_limits_meta:
            from shetabpy.http.rate_limit import (
                RateLimitBackend,
                RateLimitConfig,
                create_rate_limit_backend,
                wrap_route_handler_with_rate_limit,
            )

            active_rl_cfg = rate_limit_config
            if active_rl_cfg is None and container is not None:
                rl_cfg_spec = container.graph.get(RateLimitConfig)
                if rl_cfg_spec is not None and rl_cfg_spec.kind == "instance":
                    active_rl_cfg = cast("RateLimitConfig", rl_cfg_spec.target)
            if active_rl_cfg is None:
                active_rl_cfg = RateLimitConfig()

            active_rl_backend = rate_limit_backend
            if active_rl_backend is None and container is not None:
                rl_backend_spec = container.graph.get(RateLimitBackend)
                if rl_backend_spec is not None and rl_backend_spec.kind == "instance":
                    active_rl_backend = cast("RateLimitBackend", rl_backend_spec.target)
            if active_rl_backend is None:
                active_rl_backend = create_rate_limit_backend(active_rl_cfg)

            wrapped = wrap_route_handler_with_rate_limit(
                wrapped,
                rate_limits_meta,
                active_rl_backend,
                active_rl_cfg,
                default_scope=f"{route_def.method}:{route_def.normalized_path}",
                render_mode=effective_mode,
                set_render_mode=needs_render_mode_ctx,
            )
        if needs_outer_auth:
            assert effective_auth is not None
            wrapped = wrap_route_handler_with_auth(
                wrapped,
                effective_auth.scopes,
                www_authenticate=effective_auth.www_authenticate,
                render_mode=effective_mode,
                set_render_mode=needs_render_mode_ctx,
            )
        if route_def.middlewares:
            wrapped = wrap_route_handler_with_middlewares(
                wrapped,
                route_def.middlewares,
                render_mode=effective_mode,
                set_render_mode=needs_render_mode_ctx,
            )
        return wrapped

    static_controller_instance = (
        route_def.controller_cls()
        if route_def.controller_cls is not None and not has_ctrl_di
        else None
    )
    raw_callable: Callable[..., object] = (
        getattr(static_controller_instance, route_def.handler.__name__)
        if static_controller_instance is not None
        else route_def.handler
    )

    body_adapter: TypeAdapter[object] | None = (
        TypeAdapter(cast("type[object]", route_def.body_param.annotation))
        if route_def.body_param is not None
        else None
    )
    form_adapter: TypeAdapter[object] | None = (
        TypeAdapter(cast("type[object]", route_def.form_param.annotation))
        if route_def.form_param is not None
        else None
    )
    returns_render = _is_render_return_type(route_def.return_annotation)
    response_adapter: TypeAdapter[object] | None = (
        TypeAdapter(cast("type[object]", route_def.return_annotation))
        if route_def.return_annotation is not inspect.Signature.empty
        and route_def.return_annotation is not NoneType
        and not returns_render
        and effective_mode not in HTML_RENDER_MODES
        else None
    )
    fallback_adapter: TypeAdapter[object] = TypeAdapter(object)
    path_params_spec = route_def.path_params
    query_params_spec = route_def.query_params
    header_params_spec = route_def.header_params
    cookie_params_spec = route_def.cookie_params
    request_param_spec = route_def.request_param
    form_param_spec = route_def.form_param
    form_fields_spec = route_def.form_fields
    file_params_spec = route_def.file_params
    di_params_spec = route_def.di_params
    ctrl_di_params_spec = route_def.controller_di_params
    controller_cls = route_def.controller_cls
    handler_name = route_def.handler.__name__
    body_param_spec = route_def.body_param
    status_code = route_def.status_code
    is_async = route_def.is_async
    has_http_params = bool(
        path_params_spec
        or query_params_spec
        or header_params_spec
        or cookie_params_spec
        or request_param_spec is not None
        or form_param_spec is not None
        or form_fields_spec
        or file_params_spec
        or body_param_spec is not None
    )
    adapter = response_adapter if response_adapter is not None else fallback_adapter

    async def _send_result(
        result: object,
        scope: HTTPScope,
        receive: Receive,
        send: Send,
    ) -> None:
        if render_engine is None:
            if isinstance(result, Response):
                await result(scope, receive, send)
                return
            encoded = adapter.dump_json(result)
            await send_json_bytes(send, status_code, encoded)
            return
        if use_builtin_python:
            if isinstance(result, Response):
                await result(scope, receive, send)
                return
            if isinstance(result, SafeHTML):
                await send_html_bytes(send, status_code, result.value.encode("utf-8"))
                return
            await dispatch_python_html_result(result, scope, receive, send, status_code)
            return
        await render_engine.render(
            result,
            scope=scope,
            receive=receive,
            send=send,
            status_code=status_code,
        )

    if not needs_di and not has_http_params:

        async def _dispatch_no_params(
            scope: HTTPScope,
            receive: Receive,
            send: Send,
            path_params: dict[str, str],
        ) -> None:
            del path_params
            if needs_render_mode_ctx:
                set_active_render_mode(effective_mode)
            if effective_auth is not None and not needs_outer_auth:
                require_auth(
                    effective_auth.scopes,
                    www_authenticate=effective_auth.www_authenticate,
                )
            if default_headers:
                send = wrap_send_with_default_headers(send, default_headers)
            if is_async:
                result = await cast("Awaitable[object]", raw_callable())
            else:
                result = await asyncio.to_thread(raw_callable)
            if render_engine is None:
                if isinstance(result, Response):
                    await result(scope, receive, send)
                    return
                encoded = adapter.dump_json(result)
                await send_json_bytes(send, status_code, encoded)
                return
            await _send_result(result, scope, receive, send)

        return _finalize_dispatch(_dispatch_no_params)

    all_app_scoped_di = (
        container is not None
        and needs_di
        and all(
            (spec := container.graph.get(p.annotation)) is not None
            and spec.scope == Scope.APPLICATION
            for p in (*ctrl_di_params_spec, *di_params_spec)
        )
    )

    async def _extract_http_kwargs(
        scope: HTTPScope,
        receive: Receive,
        path_params: dict[str, str],
        multipart_data: MultipartFormData | None = None,
    ) -> dict[str, object]:
        kwargs: dict[str, object] = {}

        for p_spec in path_params_spec:
            raw_val = path_params[p_spec.name]
            kwargs[p_spec.name] = coerce_scalar(
                raw_val,
                p_spec.annotation,
                p_spec.name,
                location="path",
            )

        if query_params_spec:
            query_map = parse_query_params(scope)
            for q_spec in query_params_spec:
                q_key = q_spec.alias or q_spec.name
                values = query_map.get(q_key)
                if not values:
                    if q_spec.required:
                        msg = f"Missing required query parameter {q_key!r}."
                        raise HTTPException(
                            422,
                            msg,
                            error_code="validation_error",
                            errors=(
                                FieldError(
                                    loc=("query", q_key),
                                    message=msg,
                                    type="missing",
                                ),
                            ),
                        )
                    kwargs[q_spec.name] = q_spec.default if q_spec.has_default else None
                else:
                    kwargs[q_spec.name] = coerce_scalar(
                        values[-1],
                        q_spec.annotation,
                        q_key,
                        location="query",
                    )

        if header_params_spec:
            header_map = parse_header_map(scope)
            for h_spec in header_params_spec:
                header_key = h_spec.alias or h_spec.name
                raw_header = header_map.get(header_key)
                if raw_header is None:
                    if h_spec.required:
                        msg = f"Missing required header {header_key!r}."
                        raise HTTPException(
                            422,
                            msg,
                            error_code="validation_error",
                            errors=(
                                FieldError(
                                    loc=("header", header_key),
                                    message=msg,
                                    type="missing",
                                ),
                            ),
                        )
                    kwargs[h_spec.name] = h_spec.default if h_spec.has_default else None
                else:
                    kwargs[h_spec.name] = coerce_scalar(
                        raw_header,
                        h_spec.annotation,
                        header_key,
                        location="header",
                    )

        if cookie_params_spec:
            cookie_map = parse_cookie_map(scope)
            for c_spec in cookie_params_spec:
                cookie_key = c_spec.alias or c_spec.name
                raw_cookie = cookie_map.get(cookie_key)
                if raw_cookie is None:
                    if c_spec.required:
                        msg = f"Missing required cookie {cookie_key!r}."
                        raise HTTPException(
                            422,
                            msg,
                            error_code="validation_error",
                            errors=(
                                FieldError(
                                    loc=("cookie", cookie_key),
                                    message=msg,
                                    type="missing",
                                ),
                            ),
                        )
                    kwargs[c_spec.name] = c_spec.default if c_spec.has_default else None
                else:
                    kwargs[c_spec.name] = coerce_scalar(
                        raw_cookie,
                        c_spec.annotation,
                        cookie_key,
                        location="cookie",
                    )

        req_obj: Request | None = None
        if request_param_spec is not None:
            req_obj = Request(
                scope,
                receive,
                path_params=path_params,
                max_body_bytes=max_body_bytes,
            )
            kwargs[request_param_spec.name] = req_obj

        if file_params_spec:
            assert multipart_data is not None
            for f_spec in file_params_spec:
                f_key = f_spec.alias or f_spec.name
                kwargs[f_spec.name] = bind_file_param(
                    multipart_data,
                    name=f_spec.name,
                    wire_name=f_key,
                    is_multi=f_spec.is_multi,
                    required=f_spec.required,
                    has_default=f_spec.has_default,
                    default=f_spec.default,
                    max_bytes=f_spec.max_bytes,
                    allowed_types=f_spec.allowed_types,
                )

        if form_param_spec is not None or form_fields_spec:
            if multipart_data is not None:
                form_data = multipart_data.field_map()
            else:
                form_req = req_obj or Request(scope, receive, max_body_bytes=max_body_bytes)
                form_data = await form_req.form()

            if form_param_spec is not None and form_adapter is not None:
                if not form_data and form_param_spec.required:
                    try:
                        kwargs[form_param_spec.name] = form_adapter.validate_python(form_data)
                    except ValidationError as exc:
                        raise validation_http_exception(exc, source="form") from exc
                elif not form_data:
                    kwargs[form_param_spec.name] = (
                        form_param_spec.default if form_param_spec.has_default else None
                    )
                else:
                    try:
                        kwargs[form_param_spec.name] = form_adapter.validate_python(form_data)
                    except ValidationError as exc:
                        raise validation_http_exception(exc, source="form") from exc

            for ff_spec in form_fields_spec:
                ff_key = ff_spec.alias or ff_spec.name
                if ff_key not in form_data:
                    if ff_spec.required:
                        msg = f"Missing required form field {ff_key!r}."
                        raise HTTPException(
                            422,
                            msg,
                            error_code="validation_error",
                            errors=(
                                FieldError(
                                    loc=("form", ff_key),
                                    message=msg,
                                    type="missing",
                                ),
                            ),
                        )
                    kwargs[ff_spec.name] = ff_spec.default if ff_spec.has_default else None
                else:
                    kwargs[ff_spec.name] = coerce_scalar(
                        form_data[ff_key],
                        ff_spec.annotation,
                        ff_key,
                        location="form",
                    )

        if body_param_spec is not None and body_adapter is not None:
            raw_body = await read_request_body(receive, max_bytes=max_body_bytes)
            if not raw_body:
                if body_param_spec.required:
                    msg = f"Missing required request body for parameter {body_param_spec.name!r}."
                    raise HTTPException(
                        422,
                        msg,
                        error_code="validation_error",
                        errors=(FieldError(loc=("body",), message=msg, type="missing"),),
                    )
                kwargs[body_param_spec.name] = (
                    body_param_spec.default if body_param_spec.has_default else None
                )
            else:
                try:
                    kwargs[body_param_spec.name] = body_adapter.validate_json(raw_body)
                except ValidationError as exc:
                    raise validation_http_exception(exc, source="body") from exc

        return kwargs

    async def _dispatch_inner(
        scope: HTTPScope,
        receive: Receive,
        send: Send,
        path_params: dict[str, str],
        multipart_data: MultipartFormData | None,
    ) -> None:
        if default_headers:
            send = wrap_send_with_default_headers(send, default_headers)
        kwargs = (
            await _extract_http_kwargs(scope, receive, path_params, multipart_data)
            if has_http_params
            else {}
        )

        if not needs_di:
            if is_async:
                result = await cast("Awaitable[object]", raw_callable(**kwargs))
            else:
                result = await asyncio.to_thread(raw_callable, **kwargs)
            if render_engine is None:
                if isinstance(result, Response):
                    await result(scope, receive, send)
                    return
                encoded = adapter.dump_json(result)
                await send_json_bytes(send, status_code, encoded)
                return
            await _send_result(result, scope, receive, send)
            return

        assert container is not None
        tx_fn = None
        if route_def.transactional:
            from shetabpy.database.transactions import transaction as tx_fn

        if all_app_scoped_di and not container.has_overrides:
            target_callable = raw_callable
            ctrl_kwargs_fast: dict[str, object] = {}
            if has_ctrl_di and controller_cls is not None:
                for c_spec in ctrl_di_params_spec:
                    dep_val = container.get_singleton(c_spec.annotation)
                    if dep_val is UNSET:
                        dep_val = await container.resolve(c_spec.annotation)
                    ctrl_kwargs_fast[c_spec.name] = dep_val
                ctrl_instance = controller_cls(**ctrl_kwargs_fast)
                target_callable = getattr(ctrl_instance, handler_name)

            for d_spec in di_params_spec:
                dep_val = container.get_singleton(d_spec.annotation)
                if dep_val is UNSET:
                    dep_val = await container.resolve(d_spec.annotation)
                kwargs[d_spec.name] = dep_val

            if tx_fn is not None and route_def.transactional_session_param is not None:
                raw_sess = (
                    ctrl_kwargs_fast[route_def.transactional_session_param]
                    if route_def.transactional_session_source == "controller"
                    else kwargs[route_def.transactional_session_param]
                )
                async with tx_fn(cast("AsyncSession", raw_sess)):
                    result = await cast("Awaitable[object]", target_callable(**kwargs))
            elif is_async:
                result = await cast("Awaitable[object]", target_callable(**kwargs))
            else:
                result = await asyncio.to_thread(target_callable, **kwargs)
            if render_engine is None:
                if isinstance(result, Response):
                    await result(scope, receive, send)
                    return
                encoded = adapter.dump_json(result)
                await send_json_bytes(send, status_code, encoded)
                return
            await _send_result(result, scope, receive, send)
            return

        encoded_fallback: bytes | None = None
        async with container.create_request_scope() as req_scope:
            target_callable = raw_callable
            ctrl_kwargs: dict[str, object] = {}
            if has_ctrl_di and controller_cls is not None:
                for c_spec in ctrl_di_params_spec:
                    ctrl_kwargs[c_spec.name] = await req_scope.resolve_token(c_spec.annotation)
                ctrl_instance = controller_cls(**ctrl_kwargs)
                target_callable = getattr(ctrl_instance, handler_name)

            for d_spec in di_params_spec:
                kwargs[d_spec.name] = await req_scope.resolve_token(d_spec.annotation)

            if tx_fn is not None and route_def.transactional_session_param is not None:
                raw_sess = (
                    ctrl_kwargs[route_def.transactional_session_param]
                    if route_def.transactional_session_source == "controller"
                    else kwargs[route_def.transactional_session_param]
                )
                async with tx_fn(cast("AsyncSession", raw_sess)):
                    result = await cast("Awaitable[object]", target_callable(**kwargs))
            elif is_async:
                result = await cast("Awaitable[object]", target_callable(**kwargs))
            else:
                result = await asyncio.to_thread(target_callable, **kwargs)
            if render_engine is None:
                if isinstance(result, Response):
                    await result(scope, receive, send)
                    return
                encoded_fallback = adapter.dump_json(result)
            else:
                await _send_result(result, scope, receive, send)
                return

        await send_json_bytes(send, status_code, encoded_fallback)

    async def _dispatch(
        scope: HTTPScope,
        receive: Receive,
        send: Send,
        path_params: dict[str, str],
    ) -> None:
        if needs_render_mode_ctx:
            set_active_render_mode(effective_mode)
        if effective_auth is not None and not needs_outer_auth:
            require_auth(
                effective_auth.scopes,
                www_authenticate=effective_auth.www_authenticate,
            )
        if file_params_spec:
            allow_urlencoded = not any(f.required for f in file_params_spec)
            multipart_data = await parse_route_multipart(
                scope,
                receive,
                max_body_bytes=max_body_bytes,
                allow_urlencoded=allow_urlencoded,
            )
            try:
                await _dispatch_inner(scope, receive, send, path_params, multipart_data)
            finally:
                await multipart_data.close()
            return
        await _dispatch_inner(scope, receive, send, path_params, None)

    return _finalize_dispatch(_dispatch)


def suppress_body_send(send: Send) -> Send:
    """Wrap an ASGI Send callable so HTTP HEAD responses omit body bytes."""

    async def _head_send(message: dict[str, object]) -> None:
        if message.get("type") == "http.response.body":
            if not message.get("more_body", False):
                await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        await send(message)

    return _head_send


def compile_registry(
    registry: RouteRegistry,
    *,
    container: DIContainer | None = None,
    max_body_bytes: int = 1_048_576,
    render_registry: RenderRegistry | None = None,
    static_mounts: Sequence[StaticMount] = (),
    images_config: ImageConfig | None = None,
    require_auth_by_default: bool = False,
    cache_config: CacheConfig | None = None,
    cache_backend: CacheBackend | None = None,
    rate_limit_config: RateLimitConfig | None = None,
    rate_limit_backend: RateLimitBackend | None = None,
    csrf_config: CSRFConfig | None = None,
) -> CompiledApplication:
    """Compile a frozen RouteRegistry into an O(1)+trie ASGI HTTPHandler."""
    registry.freeze()
    matcher = registry.build_matcher(
        lambda route_def: _build_specialized_route_handler(
            route_def,
            container=container,
            max_body_bytes=max_body_bytes,
            render_registry=render_registry,
            require_auth_by_default=require_auth_by_default,
            cache_config=cache_config,
            cache_backend=cache_backend,
            rate_limit_config=rate_limit_config,
            rate_limit_backend=rate_limit_backend,
            csrf_config=csrf_config,
        )
    )
    image_responder = ImageOptimizerResponder(images_config) if images_config is not None else None
    static_responder = StaticFileResponder(static_mounts) if static_mounts else None

    async def http_handler(scope: HTTPScope, receive: Receive, send: Send) -> None:
        direct = matcher.match_static(scope["method"], scope["path"])
        if direct is not None:
            target_send = suppress_body_send(send) if scope["method"] == "HEAD" else send
            await direct(scope, receive, target_send, _EMPTY_PATH_PARAMS)
            return
        match = matcher.match(scope["method"], scope["path"])
        if match.status == "matched" and match.target is not None:
            target_send = suppress_body_send(send) if scope["method"] == "HEAD" else send
            await match.target(scope, receive, target_send, match.path_params)
            return
        if match.status == "method_not_allowed":
            allow_header = ", ".join(match.allowed_methods)
            raise HTTPException(
                405,
                f"Method {scope['method']} not allowed for {scope['path']!r}.",
                headers={"Allow": allow_header},
                error_code="method_not_allowed",
            )
        if image_responder is not None and await image_responder.try_serve(scope, receive, send):
            return
        if static_responder is not None and await static_responder.try_serve(scope, receive, send):
            return
        raise HTTPException(404, "Not Found", error_code="not_found")

    return CompiledApplication(registry=registry, matcher=matcher, http_handler=http_handler)


class _ImportTracker:
    """Tracks deterministic module symbol imports for generated Python artifacts."""

    def __init__(self) -> None:
        self._aliases: dict[tuple[str, str], str] = {}
        self._counter: int = 0

    def add(self, module_name: str, qualname: str) -> str:
        if "." in qualname and "<locals>" in qualname:
            raise CompilationError(
                f"Cannot AOT-emit local symbol {qualname!r} from {module_name!r}; "
                "route handlers and models must be defined at module scope."
            )
        key = (module_name, qualname)
        existing = self._aliases.get(key)
        if existing is not None:
            return existing
        alias = f"_sym_{self._counter}"
        self._counter += 1
        self._aliases[key] = alias
        return alias

    def render_imports(self) -> list[str]:
        lines: list[str] = []
        for (mod_name, qualname), alias in sorted(self._aliases.items()):
            top_name = qualname.split(".")[0]
            lines.append(f"from {mod_name} import {top_name} as {alias}")
        return lines


_BUILTIN_TYPE_NAMES: dict[type[object], str] = {
    str: "str",
    int: "int",
    float: "float",
    bool: "bool",
    bytes: "bytes",
    dict: "dict",
    list: "list",
    tuple: "tuple",
    set: "set",
    frozenset: "frozenset",
    object: "object",
}


def _render_type_expr(annotation: object, imports: _ImportTracker) -> str:
    if annotation is None or annotation is NoneType:
        return "None"
    if annotation is ShetabConfig:
        return "ShetabConfig"
    if isinstance(annotation, type):
        builtin_name = _BUILTIN_TYPE_NAMES.get(annotation)
        if builtin_name is not None:
            return builtin_name
        if annotation.__module__ == "builtins":
            return annotation.__name__
        return imports.add(annotation.__module__, annotation.__name__)

    origin = get_origin(annotation)
    if origin in (Union, UnionType):
        args = get_args(annotation)
        return " | ".join(_render_type_expr(arg, imports) for arg in args)

    if origin is not None:
        origin_expr = _render_type_expr(origin, imports)
        args = get_args(annotation)
        if not args:
            return origin_expr
        rendered_args = ", ".join(
            "..." if arg is Ellipsis else _render_type_expr(arg, imports) for arg in args
        )
        return f"{origin_expr}[{rendered_args}]"

    raise CompilationError(
        f"Cannot emit AOT type expression for unsupported annotation {annotation!r}."
    )


def _scalar_coercer_expr(
    param: ParamSpec,
    raw_expr: str,
    *,
    location: str = "param",
) -> str:
    target = param.annotation
    param_label = param.alias or param.name
    if target is str:
        return raw_expr
    if target is bool:
        return f"coerce_bool({raw_expr}, {param_label!r}, location={location!r})"
    if target is int:
        return f"coerce_int({raw_expr}, {param_label!r}, location={location!r})"
    if target is float:
        return f"coerce_float({raw_expr}, {param_label!r}, location={location!r})"
    if target is UUID:
        return f"coerce_uuid({raw_expr}, {param_label!r}, location={location!r})"
    raise CompilationError(f"Unsupported scalar type {target!r} for {param.name!r}.")


@dataclass(frozen=True, slots=True)
class BuildArtifactResult:
    """Summary of generated AOT build artifacts (always using relative output paths)."""

    compiled_app_path: Path
    manifest_path: Path
    types_path: Path
    openapi_path: Path
    route_count: int
    ssg_count: int = 0


def _can_inline_route_di(route_def: RouteDefinition, di_graph: DependencyGraph | None) -> bool:
    """Return True if all transitive DI dependencies for *route_def* can be AOT-inlined."""
    if di_graph is None or route_def.transactional:
        return False

    visiting: set[object] = set()
    visited: set[object] = set()

    def _check_token(token: object) -> bool:
        if token in visited:
            return True
        if token in visiting:
            return False
        spec = di_graph.get(token)
        if spec is None:
            return False
        if spec.scope == Scope.APPLICATION:
            visited.add(token)
            return True
        if spec.kind not in ("class", "sync_factory", "async_factory"):
            return False
        if "<locals>" in spec.target_qualname or "." in spec.target_qualname:
            return False
        if (
            spec.kind == "class"
            and isinstance(spec.target, type)
            and any(
                get_server_cache_metadata(v) is not None
                or get_transactional_metadata(v) is not None
                for v in spec.target.__dict__.values()
                if callable(v)
            )
        ):
            return False
        visiting.add(token)
        for dep in spec.dependencies:
            if not _check_token(dep.token):
                return False
        visiting.remove(token)
        visited.add(token)
        return True

    for param in (*route_def.controller_di_params, *route_def.di_params):
        if not _check_token(param.annotation):
            return False
    return True


def _emit_route_di_inlined(
    *,
    route_def: RouteDefinition,
    di_graph: DependencyGraph,
    imports: _ImportTracker,
    handler_alias: str,
    call_target: str,
    base_call_args: list[str],
    is_router_entry: bool,
    indent: str,
) -> list[str]:
    """Emit fast-path DI resolution for *route_def* inside `if not container.has_overrides:`."""
    emitted: list[str] = []
    inner = f"{indent}    "
    var_counter = 0
    app_cache: dict[object, str] = {}
    req_cache: dict[object, str] = {}

    def _emit_dep(token: object) -> str:
        nonlocal var_counter
        spec = di_graph.get(token)
        assert spec is not None

        if spec.scope == Scope.APPLICATION:
            cached = app_cache.get(token)
            if cached is not None:
                return cached
            tok_expr = _render_type_expr(token, imports)
            raw_var = f"_raw_{var_counter}"
            dep_var = f"_adep_{var_counter}"
            var_counter += 1
            emitted.extend(
                [
                    f"{inner}{raw_var} = container.get_singleton({tok_expr})",
                    f"{inner}if {raw_var} is UNSET:",
                    f"{inner}    {raw_var} = await container.resolve({tok_expr})",
                    f"{inner}{dep_var} = cast({tok_expr}, {raw_var})",
                ]
            )
            app_cache[token] = dep_var
            return dep_var

        if spec.scope == Scope.REQUEST:
            cached_req = req_cache.get(token)
            if cached_req is not None:
                return cached_req

        dep_args = [f"{dep.name}={_emit_dep(dep.token)}" for dep in spec.dependencies]
        target_sym = imports.add(spec.target_module, spec.target_qualname)
        joined = ", ".join(dep_args)
        var_prefix = "_rdep" if spec.scope == Scope.REQUEST else "_tdep"
        dep_var = f"{var_prefix}_{var_counter}"
        var_counter += 1
        if spec.kind == "async_factory":
            emitted.append(f"{inner}{dep_var} = await {target_sym}({joined})")
        else:
            emitted.append(f"{inner}{dep_var} = {target_sym}({joined})")

        if spec.scope == Scope.REQUEST:
            req_cache[token] = dep_var
        return dep_var

    if route_def.controller_di_params:
        ctrl_args: list[str] = []
        for c_spec in route_def.controller_di_params:
            c_var = _emit_dep(c_spec.annotation)
            ctrl_args.append(f"{c_spec.name}={c_var}")
        emitted.append(f"{inner}_ctrl_inst = {handler_alias}({', '.join(ctrl_args)})")

    fast_call_args = list(base_call_args)
    for d_spec in route_def.di_params:
        d_var = _emit_dep(d_spec.annotation)
        fast_call_args.append(f"{d_spec.name}={d_var}")

    joined_args = ", ".join(fast_call_args)
    if route_def.is_async:
        if is_router_entry:
            emitted.append(
                f"{inner}_result = await cast('Awaitable[object]', {call_target}({joined_args}))"
            )
        else:
            emitted.append(f"{inner}_result = await {call_target}({joined_args})")
    else:
        emitted.append(
            f"{inner}_result = await asyncio.to_thread({call_target}"
            + (f", {joined_args}" if joined_args else "")
            + ")"
        )
    return emitted


def render_compiled_app_source(
    registry: RouteRegistry,
    *,
    di_graph: DependencyGraph | None = None,
    max_body_bytes: int = 1_048_576,
    app_settings: AppBuildSettings | None = None,
    templates_config: TemplateConfig | None = None,
    compiled_templates_dir: str | None = None,
    react_config: ReactConfig | None = None,
    images_config: ImageConfig | None = None,
    image_manifest_path: str | None = None,
    ssg_pages: Sequence[SSGPageRecord] = (),
    startup_hooks: Sequence[LifecycleHook] = (),
    shutdown_hooks: Sequence[LifecycleHook] = (),
) -> str:
    """Generate deterministic Python source code for pre-wired AOT request dispatch."""
    routes = registry.freeze()
    default_render_mode: RenderMode | None = (
        app_settings.rendering.default_mode
        if app_settings is not None and app_settings.rendering is not None
        else None
    )
    effective_modes: list[RenderMode | None] = [
        route_def.render_mode if route_def.render_mode is not None else default_render_mode
        for route_def in routes
    ]

    pre_rendered_ssg_routes: set[str] = {rec.source_route for rec in ssg_pages}
    has_dynamic_ssg_routes = any(
        effective_modes[idx] == "ssg" and route_def.normalized_path not in pre_rendered_ssg_routes
        for idx, route_def in enumerate(routes)
    )
    has_pre_rendered_ssg = bool(ssg_pages)
    for rec in ssg_pages:
        if Path(rec.file_path).is_absolute():
            raise ConfigurationError(
                f"SSG page path {rec.file_path!r} must be a project-relative path."
            )

    active_runtime_routes = [
        route_def
        for idx, route_def in enumerate(routes)
        if not (
            effective_modes[idx] == "ssg" and route_def.normalized_path in pre_rendered_ssg_routes
        )
    ]

    has_di_providers = di_graph is not None and any(
        spec.kind != "instance" for spec in di_graph.providers.values()
    )
    has_di_routes = any(r.di_params or r.controller_di_params for r in active_runtime_routes)
    has_di = has_di_providers or has_di_routes
    has_cached_routes = any(r.server_cache is not None for r in active_runtime_routes)
    has_rate_limited_routes = any(bool(r.rate_limits) for r in active_runtime_routes)
    has_default_headers = any(bool(r.response_headers) for r in active_runtime_routes)
    has_multipart_routes = any(bool(r.file_params) for r in active_runtime_routes)
    has_transactional_routes = any(r.transactional for r in active_runtime_routes)
    uses_matcher_builder = has_di or has_cached_routes or has_rate_limited_routes

    has_app_csrf = app_settings is not None and app_settings.csrf is not None
    has_route_csrf_wrappers = any(
        r.csrf_required is True or (r.csrf_required is None and has_app_csrf)
        for r in active_runtime_routes
    )
    needs_standalone_csrf_default = (
        any(r.csrf_required is True for r in active_runtime_routes) and not has_app_csrf
    )
    has_csrf_config_usage = has_app_csrf or needs_standalone_csrf_default
    effective_trusted_proxies: tuple[str, ...] = (
        app_settings.trusted_proxies if app_settings is not None else ()
    )

    ssg_route_by_path: dict[str, RouteDefinition] = {
        r.normalized_path: r for idx, r in enumerate(routes) if effective_modes[idx] == "ssg"
    }
    ssg_cache_control_list: list[str] = []
    ssg_extra_headers_list: list[tuple[ASGIHeader, ...]] = []
    for rec in ssg_pages:
        src_route = ssg_route_by_path.get(rec.source_route)
        cc_val = (
            src_route.cache_control.header_value
            if src_route is not None and src_route.cache_control is not None
            else "public, max-age=3600"
        )
        extra_hdrs: tuple[ASGIHeader, ...] = (
            tuple((k, v) for k, v in src_route.response_headers if k.lower() != b"cache-control")
            if src_route is not None
            else ()
        )
        ssg_cache_control_list.append(cc_val)
        ssg_extra_headers_list.append(extra_hdrs)
    has_ssg_extra_headers = any(bool(hdrs) for hdrs in ssg_extra_headers_list)
    needs_default_headers_helper = has_default_headers or has_ssg_extra_headers

    has_cors = app_settings is not None and app_settings.cors is not None
    has_sec_headers = app_settings is not None and app_settings.security_headers is not None
    has_middlewares = app_settings is not None and bool(app_settings.middlewares)
    effective_require_auth = (
        app_settings.require_auth_by_default if app_settings is not None else False
    )
    effective_auths: list[AuthMetadata | None] = [
        route_def.auth
        if route_def.auth is not None
        else (AuthMetadata() if effective_require_auth and not route_def.is_public else None)
        for route_def in routes
    ]
    has_route_auth = any(
        effective_auths[idx] is not None
        and not (
            effective_modes[idx] == "ssg" and route_def.normalized_path in pre_rendered_ssg_routes
        )
        for idx, route_def in enumerate(routes)
    )
    has_cached_route_auth = any(
        effective_auths[idx] is not None
        and (
            route_def.server_cache is not None
            or bool(route_def.rate_limits)
            or route_def.csrf_required is True
            or (route_def.csrf_required is None and has_app_csrf)
        )
        and not (
            effective_modes[idx] == "ssg" and route_def.normalized_path in pre_rendered_ssg_routes
        )
        for idx, route_def in enumerate(routes)
    )
    has_route_middlewares = any(
        bool(route_def.middlewares)
        and not (
            effective_modes[idx] == "ssg" and route_def.normalized_path in pre_rendered_ssg_routes
        )
        for idx, route_def in enumerate(routes)
    )

    def _is_top_level_symbol(obj: object) -> bool:
        mod = getattr(obj, "__module__", None)
        qual = getattr(obj, "__qualname__", None)
        return (
            isinstance(mod, str)
            and isinstance(qual, str)
            and "<locals>" not in qual
            and "<lambda>" not in qual
            and "." not in qual
        )

    needs_server_cache_meta_type = False
    needs_resolve_cache_meta_helper = False
    for route_def in active_runtime_routes:
        cache_meta = route_def.server_cache
        if cache_meta is None:
            continue
        needs_server_cache_meta_type = True
        key_ok = (
            cache_meta.key is None
            or isinstance(cache_meta.key, str)
            or _is_top_level_symbol(cache_meta.key)
        )
        cond_ok = cache_meta.condition is None or _is_top_level_symbol(cache_meta.condition)
        if not (key_ok and cond_ok):
            needs_resolve_cache_meta_helper = True
    needs_rl_meta_type = False
    needs_resolve_rl_meta_helper = False
    for route_def in active_runtime_routes:
        if not route_def.rate_limits:
            continue
        needs_rl_meta_type = True
        if not all(
            isinstance(rule.key, str) or _is_top_level_symbol(rule.key)
            for rule in route_def.rate_limits
        ):
            needs_resolve_rl_meta_helper = True
    needs_resolve_route_mw_helper = False
    for idx, route_def in enumerate(routes):
        if not route_def.middlewares or (
            effective_modes[idx] == "ssg" and route_def.normalized_path in pre_rendered_ssg_routes
        ):
            continue
        is_router = (
            route_def.router_module is not None
            and route_def.router_name is not None
            and route_def.router_entry_index is not None
        )
        if is_router:
            continue
        all_top_level = all(
            isinstance(getattr(mw, "__module__", None), str)
            and isinstance(getattr(mw, "__qualname__", None), str)
            and "<locals>" not in str(getattr(mw, "__qualname__", ""))
            and "." not in str(getattr(mw, "__qualname__", ""))
            for mw in route_def.middlewares
        )
        if not all_top_level:
            needs_resolve_route_mw_helper = True
            break

    has_react_routes = any(mode == "react" for mode in effective_modes)
    has_runtime_react = has_react_routes or (
        has_dynamic_ssg_routes and bool(extract_static_react_references(routes))
    )
    resolved_react: ReactConfig | None = None
    if (
        has_runtime_react
        or react_config is not None
        or (app_settings is not None and app_settings.react is not None)
    ):
        resolved_react = (
            react_config
            or (app_settings.react if app_settings is not None else None)
            or load_pyproject_react_config()
            or ReactConfig()
        )
        for field_label, path_val in (
            ("frontend_dir", resolved_react.frontend_dir),
            ("pages_dir", resolved_react.pages_dir),
            ("assets_dir", resolved_react.assets_dir),
            ("ssr_dir", resolved_react.ssr_dir),
        ):
            if Path(path_val).is_absolute():
                raise ConfigurationError(
                    f"ReactConfig.{field_label} ({path_val!r}) must be a project-relative path "
                    "for portable AOT builds."
                )

    resolved_images: ImageConfig | None = (
        images_config
        or (app_settings.images if app_settings is not None else None)
        or load_pyproject_images_config()
    )
    if resolved_images is not None:
        for img_dir in resolved_images.source_dirs:
            if Path(img_dir).is_absolute():
                raise ConfigurationError(
                    f"ImageConfig.source_dirs entry {img_dir!r} must be a project-relative path."
                )
        if Path(resolved_images.cache_dir).is_absolute():
            raise ConfigurationError(
                f"ImageConfig.cache_dir {resolved_images.cache_dir!r} must be project-relative."
            )
    if image_manifest_path is not None and Path(image_manifest_path).is_absolute():
        raise ConfigurationError(
            f"Image manifest path {image_manifest_path!r} must be project-relative."
        )

    combined_static_mounts: list[StaticMount] = (
        list(app_settings.static_mounts) if app_settings is not None else []
    )
    if resolved_react is not None and not any(
        m.url_prefix == resolved_react.assets_url_prefix for m in combined_static_mounts
    ):
        combined_static_mounts.append(
            StaticMount(
                url_prefix=resolved_react.assets_url_prefix,
                directory=Path(resolved_react.assets_dir).as_posix(),
                immutable=True,
            )
        )
    has_static_mounts = bool(combined_static_mounts)
    for mount in combined_static_mounts:
        if Path(mount.directory).is_absolute():
            raise ConfigurationError(
                f"StaticMount directory {mount.directory!r} must be a project-relative path "
                "for portable AOT builds."
            )

    has_rendering_config = default_render_mode is not None
    has_template_routes = any(mode == "template" for mode in effective_modes)
    has_runtime_templates = has_template_routes or (
        has_dynamic_ssg_routes and bool(extract_static_template_references(routes))
    )
    resolved_templates: TemplateConfig | None = None
    if (
        has_runtime_templates
        or templates_config is not None
        or (app_settings is not None and app_settings.templates is not None)
    ):
        resolved_templates = (
            templates_config
            or (app_settings.templates if app_settings is not None else None)
            or load_pyproject_templates_config()
            or TemplateConfig()
        )
        for tpl_dir in resolved_templates.directories:
            if Path(tpl_dir).is_absolute():
                raise ConfigurationError(
                    f"Template directory {tpl_dir!r} must be a project-relative path "
                    "for portable AOT builds."
                )
        if compiled_templates_dir is not None and Path(compiled_templates_dir).is_absolute():
            raise ConfigurationError(
                f"Compiled template directory {compiled_templates_dir!r} must be relative."
            )
    needs_send_html_bytes = any(
        effective_modes[idx] == "python" and _is_safe_html_type(r.return_annotation)
        for idx, r in enumerate(routes)
    )
    needs_dispatch_python_html = any(
        effective_modes[idx] == "python"
        and not _is_response_type(r.return_annotation)
        and not _is_safe_html_type(r.return_annotation)
        for idx, r in enumerate(routes)
    )
    has_render_mode_ctx = has_pre_rendered_ssg or any(
        (mode in HTML_RENDER_MODES) or (mode == "json" and default_render_mode in HTML_RENDER_MODES)
        for mode in effective_modes
    )

    imports = _ImportTracker()
    asgi_imports = ["HTTPScope", "Receive", "Send"]
    if needs_default_headers_helper:
        asgi_imports.insert(0, "ASGIHeader")
    if needs_send_html_bytes:
        asgi_imports.append("send_html_bytes")
    asgi_imports.append("send_json_bytes")
    cache_imports = ["CacheBackend", "CacheConfig", "create_cache_backend"]
    if has_cached_routes:
        cache_imports.append("wrap_route_handler_with_cache")
    rl_imports = ["RateLimitBackend", "RateLimitConfig", "create_rate_limit_backend"]
    if has_rate_limited_routes:
        rl_imports.append("wrap_route_handler_with_rate_limit")
    csrf_imports: list[str] = []
    if has_csrf_config_usage:
        csrf_imports.append("CSRFConfig")
    if has_route_csrf_wrappers:
        csrf_imports.append("wrap_route_handler_with_csrf")
    meta_imports: list[str] = []
    if needs_rl_meta_type:
        meta_imports.append("RateLimitMetadata")
    if needs_server_cache_meta_type:
        meta_imports.append("ServerCacheMetadata")
    lines: list[str] = [
        '"""Auto-generated by `shetabpy build`. Do not edit manually."""',
        "",
        "from __future__ import annotations",
        "",
        "import asyncio",
        "from collections.abc import Awaitable, Callable",
        "from typing import cast",
        "",
        "from pydantic import TypeAdapter, ValidationError",
        "",
        "from shetabpy.application import Shetab",
        f"from shetabpy.cache import {', '.join(cache_imports)}",
        "from shetabpy.config import ShetabConfig",
        f"from shetabpy.core.asgi import {', '.join(asgi_imports)}",
        "from shetabpy.core.compiler import (",
        "    coerce_bool,",
        "    coerce_float,",
        "    coerce_int,",
        "    coerce_uuid,",
        "    parse_cookie_map,",
        "    parse_header_map,",
        *(["    parse_route_multipart,"] if has_multipart_routes else []),
        "    parse_query_params,",
        "    read_request_body,",
        *(["    resolve_rate_limit_metadata_from_target,"] if needs_resolve_rl_meta_helper else []),
        *(["    resolve_route_middlewares_from_targets,"] if needs_resolve_route_mw_helper else []),
        *(
            ["    resolve_server_cache_metadata_from_target,"]
            if needs_resolve_cache_meta_helper
            else []
        ),
        "    suppress_body_send,",
        *(["    wrap_route_handler_with_auth,"] if has_cached_route_auth else []),
        *(["    wrap_route_handler_with_middlewares,"] if has_route_middlewares else []),
        *(["    wrap_send_with_default_headers,"] if needs_default_headers_helper else []),
        ")",
        *(
            [f"from shetabpy.core.metadata import {', '.join(meta_imports)}"]
            if meta_imports
            else []
        ),
        *([f"from shetabpy.http.csrf import {', '.join(csrf_imports)}"] if csrf_imports else []),
        *(["from shetabpy.http.multipart import bind_file_param"] if has_multipart_routes else []),
        f"from shetabpy.http.rate_limit import {', '.join(rl_imports)}",
        "from shetabpy.http.request import Request",
        "from shetabpy.http.response import Response",
        "from shetabpy.storage import StorageBackend, StorageConfig, create_storage_backend",
    ]
    if has_render_mode_ctx:
        lines.append("from shetabpy.core.context import set_active_render_mode")
    if needs_send_html_bytes or needs_dispatch_python_html:
        html_imports: list[str] = []
        if needs_send_html_bytes:
            html_imports.append("SafeHTML")
        if needs_dispatch_python_html:
            html_imports.append("dispatch_python_html_result")
        lines.append(f"from shetabpy.rendering.html import {', '.join(html_imports)}")
    if has_rendering_config:
        lines.append("from shetabpy.rendering.types import RenderingConfig")
    if has_static_mounts:
        lines.append("from shetabpy.rendering.static import StaticFileResponder, StaticMount")
    if has_pre_rendered_ssg:
        lines.append("from pathlib import Path")
        lines.append("from shetabpy.rendering.static import serve_static_file")
    if resolved_templates is not None:
        lines.append(
            "from shetabpy.rendering.templates.engine import JinjaTemplateEngine, TemplateConfig"
        )
    if resolved_images is not None:
        lines.append(
            "from shetabpy.rendering.images import ("
            "ImageConfig, ImageManifest, ImageOptimizerResponder, RemoteImagePattern)"
        )
    if resolved_react is not None and has_runtime_react:
        has_file_routes = any(get_file_route_marker(r.handler) is not None for r in routes)
        react_types_import = "React, ReactConfig" if has_file_routes else "ReactConfig"
        lines.extend(
            [
                "from shetabpy.rendering.react.renderer import ReactRenderer",
                "from shetabpy.rendering.react.runtime import NodeSSRPool",
                f"from shetabpy.rendering.react.types import {react_types_import}",
            ]
        )
    if has_dynamic_ssg_routes:
        lines.append("from shetabpy.rendering.react.ssg import DynamicSSGEngine")
        lines.append("from shetabpy.rendering.registry import RenderRegistry")
    if has_middlewares or has_route_middlewares:
        lines.append("from shetabpy.http.middleware import Middleware")
    if has_cors or has_sec_headers or has_route_auth:
        sec_imports: list[str] = []
        if has_cors:
            sec_imports.append("CORSConfig")
        if has_sec_headers:
            sec_imports.append("SecurityHeadersConfig")
        if has_route_auth:
            sec_imports.append("require_auth")
        lines.append(f"from shetabpy.http.security import {', '.join(sec_imports)}")
    if has_di:
        lines.append("from shetabpy.di import UNSET, DIContainer, DependencyGraph")
    if has_transactional_routes:
        lines.append("from shetabpy.database.transactions import transaction")
    lines.extend(
        [
            "from shetabpy.exceptions import FieldError, HTTPException, validation_http_exception",
            "from shetabpy.routing.matching import RouteMatcher",
            "",
            "type _RouteHandler = Callable[",
            "    [HTTPScope, Receive, Send, dict[str, str]], Awaitable[None]",
            "]",
            "_EMPTY_PATH_PARAMS: dict[str, str] = {}",
            "",
        ]
    )

    adapter_lines: list[str] = []
    controller_lines: list[str] = []
    handler_lines: list[str] = []
    matcher_lines: list[str] = []
    di_lines: list[str] = []

    if has_di:
        di_lines.extend(
            [
                "def _build_di_graph(",
                "    config: ShetabConfig,",
                "    cache_config: CacheConfig,",
                "    cache_backend: CacheBackend,",
                "    rate_limit_config: RateLimitConfig,",
                "    rate_limit_backend: RateLimitBackend,",
                "    storage_config: StorageConfig,",
                "    storage_backend: StorageBackend,",
                ") -> DependencyGraph:",
                "    graph = DependencyGraph()",
                "    graph.add_instance(ShetabConfig, config, replace=True)",
                "    graph.add_instance(CacheConfig, cache_config, replace=True)",
                "    graph.add_instance(CacheBackend, cache_backend, replace=True)",
                "    graph.add_instance(RateLimitConfig, rate_limit_config, replace=True)",
                "    graph.add_instance(RateLimitBackend, rate_limit_backend, replace=True)",
                "    graph.add_instance(StorageConfig, storage_config, replace=True)",
                "    graph.add_instance(StorageBackend, storage_backend, replace=True)",
            ]
        )
        if di_graph is not None:
            for spec in sorted(di_graph.providers.values(), key=lambda s: token_label(s.token)):
                if spec.kind == "instance":
                    continue
                sym = imports.add(spec.target_module, spec.target_qualname)
                if spec.kind == "class":
                    di_lines.append(f"    graph.add_service({sym})")
                else:
                    di_lines.append(f"    graph.add_provider({sym})")
        required_exprs: list[str] = []
        for route_def in active_runtime_routes:
            for p in (*route_def.di_params, *route_def.controller_di_params):
                required_exprs.append(_render_type_expr(p.annotation, imports))
        if required_exprs:
            di_lines.append(f"    graph.validate(required_tokens=[{', '.join(required_exprs)}])")
        else:
            di_lines.append("    graph.validate()")
        di_lines.append("    return graph")
        di_lines.append("")

    controller_aliases: dict[type[object], str] = {}

    for idx, route_def in enumerate(routes):
        effective_mode = effective_modes[idx]
        effective_auth = effective_auths[idx]
        if effective_mode == "ssg" and route_def.normalized_path in pre_rendered_ssg_routes:
            continue
        file_route_marker = get_file_route_marker(route_def.handler)
        if file_route_marker is not None:
            fn_name = f"_route_{idx}"
            outer_indent = "" if not uses_matcher_builder else "    "
            inner_indent = "    " if not uses_matcher_builder else "        "
            if route_def.response_headers:
                adapter_lines.append(
                    f"_DEFAULT_HEADERS_{idx}: tuple[ASGIHeader, ...] = "
                    f"{route_def.response_headers!r}"
                )
            handler_lines.extend(
                [
                    f"{outer_indent}async def {fn_name}(",
                    f"{inner_indent}scope: HTTPScope,",
                    f"{inner_indent}receive: Receive,",
                    f"{inner_indent}send: Send,",
                    f"{inner_indent}path_params: dict[str, str],",
                    f"{outer_indent}) -> None:",
                    f"{inner_indent}set_active_render_mode('react')",
                    *(
                        [
                            f"{inner_indent}require_auth("
                            f"{effective_auth.scopes!r}, "
                            f"www_authenticate={effective_auth.www_authenticate!r})"
                        ]
                        if effective_auth is not None
                        else []
                    ),
                    *(
                        [
                            f"{inner_indent}send = wrap_send_with_default_headers("
                            f"send, _DEFAULT_HEADERS_{idx})"
                        ]
                        if route_def.response_headers
                        else []
                    ),
                    f"{inner_indent}_req = Request(scope, receive, path_params=path_params)",
                    (
                        f"{inner_indent}await _REACT_RENDERER.render("
                        f"React({file_route_marker.component!r}, "
                        f"props={{'params': path_params, 'query': dict(_req.query_params)}}), "
                        f"scope=scope, receive=receive, send=send, status_code=200)"
                    ),
                    "",
                ]
            )
            matcher_indent = "    " if uses_matcher_builder else ""
            matcher_lines.append(
                f"{matcher_indent}matcher.add('GET', {route_def.normalized_path!r}, {fn_name})"
            )
            continue
        is_python_html_route = effective_mode == "python"
        is_template_route = effective_mode == "template"
        is_react_route = effective_mode == "react"
        is_dynamic_ssg_route = effective_mode == "ssg"
        is_html_mode_route = effective_mode in HTML_RENDER_MODES
        route_sets_render_ctx = (effective_mode in HTML_RENDER_MODES) or (
            effective_mode == "json" and default_render_mode in HTML_RENDER_MODES
        )
        has_ctrl_di = bool(route_def.controller_di_params)
        has_route_di = bool(route_def.di_params)
        route_needs_di = has_ctrl_di or has_route_di

        handler_alias = ""
        is_router_entry = False
        if (
            "<locals>" in route_def.handler_qualname
            and route_def.router_module is not None
            and route_def.router_name is not None
            and route_def.router_entry_index is not None
        ):
            is_router_entry = True
            router_alias = imports.add(route_def.router_module, route_def.router_name)
            call_target = f"{router_alias}.entry_handler({route_def.router_entry_index})"
        else:
            handler_alias = (
                imports.add(
                    route_def.controller_cls.__module__,
                    route_def.controller_cls.__name__,
                )
                if route_def.controller_cls is not None
                else imports.add(route_def.handler_module, route_def.handler_qualname)
            )
            call_target = handler_alias
            if route_def.controller_cls is not None and not has_ctrl_di:
                ctrl_alias = controller_aliases.get(route_def.controller_cls)
                if ctrl_alias is None:
                    ctrl_alias = f"_ctrl_{len(controller_aliases)}"
                    controller_aliases[route_def.controller_cls] = ctrl_alias
                    controller_lines.append(f"{ctrl_alias} = {handler_alias}()")
                call_target = f"{ctrl_alias}.{route_def.handler.__name__}"
            elif route_def.controller_cls is not None and has_ctrl_di:
                call_target = f"_ctrl_inst.{route_def.handler.__name__}"

        body_adapter_name: str | None = None
        if route_def.body_param is not None:
            body_adapter_name = f"_BODY_ADAPTER_{idx}"
            body_type_expr = _render_type_expr(route_def.body_param.annotation, imports)
            adapter_lines.append(
                f"{body_adapter_name}: TypeAdapter[{body_type_expr}] = "
                f"TypeAdapter({body_type_expr})"
            )

        form_adapter_name: str | None = None
        if route_def.form_param is not None:
            form_adapter_name = f"_FORM_ADAPTER_{idx}"
            form_type_expr = _render_type_expr(route_def.form_param.annotation, imports)
            adapter_lines.append(
                f"{form_adapter_name}: TypeAdapter[{form_type_expr}] = "
                f"TypeAdapter({form_type_expr})"
            )

        returns_response = _is_response_type(route_def.return_annotation)
        returns_safe_html = _is_safe_html_type(route_def.return_annotation)
        returns_render = _is_render_return_type(route_def.return_annotation)
        resp_adapter_name: str | None = None
        if not is_html_mode_route and not returns_render:
            resp_adapter_name = f"_RESP_ADAPTER_{idx}"
            if (
                route_def.return_annotation is not inspect.Signature.empty
                and route_def.return_annotation is not NoneType
            ):
                resp_type_expr = _render_type_expr(route_def.return_annotation, imports)
                adapter_lines.append(
                    f"{resp_adapter_name}: TypeAdapter[{resp_type_expr}] = "
                    f"TypeAdapter({resp_type_expr})"
                )
            else:
                adapter_lines.append(
                    f"{resp_adapter_name}: TypeAdapter[object] = TypeAdapter(object)"
                )

        if route_def.response_headers:
            adapter_lines.append(
                f"_DEFAULT_HEADERS_{idx}: tuple[ASGIHeader, ...] = {route_def.response_headers!r}"
            )

        fn_name = f"_route_{idx}"
        indent = "    " if not uses_matcher_builder else "        "
        handler_lines.extend(
            [
                f"{indent[:-4] if uses_matcher_builder else ''}async def {fn_name}(",
                f"{indent}scope: HTTPScope,",
                f"{indent}receive: Receive,",
                f"{indent}send: Send,",
                f"{indent}path_params: dict[str, str],",
                f"{indent[:-4] if uses_matcher_builder else ''}) -> None:",
            ]
        )
        route_csrf_active = route_def.csrf_required is True or (
            route_def.csrf_required is None and has_app_csrf
        )
        route_needs_outer_auth = effective_auth is not None and (
            route_def.server_cache is not None or bool(route_def.rate_limits) or route_csrf_active
        )
        if route_sets_render_ctx:
            handler_lines.append(f"{indent}set_active_render_mode({effective_mode!r})")
        if effective_auth is not None and not route_needs_outer_auth:
            handler_lines.append(
                f"{indent}require_auth("
                f"{effective_auth.scopes!r}, "
                f"www_authenticate={effective_auth.www_authenticate!r})"
            )
        if route_def.response_headers:
            handler_lines.append(
                f"{indent}send = wrap_send_with_default_headers(send, _DEFAULT_HEADERS_{idx})"
            )

        call_args: list[str] = []
        for p_spec in route_def.path_params:
            expr = _scalar_coercer_expr(p_spec, f"path_params[{p_spec.name!r}]", location="path")
            var_name = f"_p_{p_spec.name}"
            handler_lines.append(f"{indent}{var_name} = {expr}")
            call_args.append(f"{p_spec.name}={var_name}")

        if route_def.query_params:
            handler_lines.append(f"{indent}_query = parse_query_params(scope)")
            for q_spec in route_def.query_params:
                q_key = q_spec.alias or q_spec.name
                q_vals = f"_qvals_{q_spec.name}"
                q_var = f"_q_{q_spec.name}"
                handler_lines.append(f"{indent}{q_vals} = _query.get({q_key!r})")
                handler_lines.append(f"{indent}if not {q_vals}:")
                if q_spec.required:
                    msg = repr(f"Missing required query parameter {q_key!r}.")
                    err_expr = (
                        f"(FieldError(loc=('query', {q_key!r}), message={msg}, type='missing'),)"
                    )
                    handler_lines.append(
                        f"{indent}    raise HTTPException("
                        f"422, {msg}, error_code='validation_error', errors={err_expr})"
                    )
                else:
                    default_expr = repr(q_spec.default) if q_spec.has_default else "None"
                    handler_lines.append(f"{indent}    {q_var} = {default_expr}")
                handler_lines.append(f"{indent}else:")
                coerced_q = _scalar_coercer_expr(q_spec, f"{q_vals}[-1]", location="query")
                handler_lines.append(f"{indent}    {q_var} = {coerced_q}")
                call_args.append(f"{q_spec.name}={q_var}")

        if route_def.header_params:
            handler_lines.append(f"{indent}_headers = parse_header_map(scope)")
            for h_idx, h_spec in enumerate(route_def.header_params):
                h_key = h_spec.alias or h_spec.name
                h_raw = f"_hraw_{h_idx}"
                h_var = f"_h_{h_idx}"
                handler_lines.append(f"{indent}{h_raw} = _headers.get({h_key!r})")
                handler_lines.append(f"{indent}if {h_raw} is None:")
                if h_spec.required:
                    msg = repr(f"Missing required header {h_key!r}.")
                    err_expr = (
                        f"(FieldError(loc=('header', {h_key!r}), message={msg}, type='missing'),)"
                    )
                    handler_lines.append(
                        f"{indent}    raise HTTPException("
                        f"422, {msg}, error_code='validation_error', errors={err_expr})"
                    )
                else:
                    default_expr = repr(h_spec.default) if h_spec.has_default else "None"
                    handler_lines.append(f"{indent}    {h_var} = {default_expr}")
                handler_lines.append(f"{indent}else:")
                coerced_h = _scalar_coercer_expr(h_spec, h_raw, location="header")
                handler_lines.append(f"{indent}    {h_var} = {coerced_h}")
                call_args.append(f"{h_spec.name}={h_var}")

        if route_def.cookie_params:
            handler_lines.append(f"{indent}_cookies = parse_cookie_map(scope)")
            for c_idx, c_spec in enumerate(route_def.cookie_params):
                c_key = c_spec.alias or c_spec.name
                c_raw = f"_craw_{c_idx}"
                c_var = f"_c_{c_idx}"
                handler_lines.append(f"{indent}{c_raw} = _cookies.get({c_key!r})")
                handler_lines.append(f"{indent}if {c_raw} is None:")
                if c_spec.required:
                    msg = repr(f"Missing required cookie {c_key!r}.")
                    err_expr = (
                        f"(FieldError(loc=('cookie', {c_key!r}), message={msg}, type='missing'),)"
                    )
                    handler_lines.append(
                        f"{indent}    raise HTTPException("
                        f"422, {msg}, error_code='validation_error', errors={err_expr})"
                    )
                else:
                    default_expr = repr(c_spec.default) if c_spec.has_default else "None"
                    handler_lines.append(f"{indent}    {c_var} = {default_expr}")
                handler_lines.append(f"{indent}else:")
                coerced_c = _scalar_coercer_expr(c_spec, c_raw, location="cookie")
                handler_lines.append(f"{indent}    {c_var} = {coerced_c}")
                call_args.append(f"{c_spec.name}={c_var}")

        if route_def.request_param is not None:
            handler_lines.append(
                f"{indent}_req_obj = Request(scope, receive, "
                f"path_params=path_params, max_body_bytes={max_body_bytes})"
            )
            call_args.append(f"{route_def.request_param.name}=_req_obj")

        if route_def.file_params:
            allow_urlencoded = not any(f.required for f in route_def.file_params)
            handler_lines.extend(
                [
                    f"{indent}async with await parse_route_multipart(",
                    f"{indent}    scope,",
                    f"{indent}    receive,",
                    f"{indent}    max_body_bytes={max_body_bytes},",
                    f"{indent}    allow_urlencoded={allow_urlencoded!r},",
                    f"{indent}) as _multipart:",
                ]
            )
            indent = f"{indent}    "
            for f_idx, f_spec in enumerate(route_def.file_params):
                f_key = f_spec.alias or f_spec.name
                f_var = f"_file_{f_idx}"
                handler_lines.extend(
                    [
                        f"{indent}{f_var} = bind_file_param(",
                        f"{indent}    _multipart,",
                        f"{indent}    name={f_spec.name!r},",
                        f"{indent}    wire_name={f_key!r},",
                        f"{indent}    is_multi={f_spec.is_multi!r},",
                        f"{indent}    required={f_spec.required!r},",
                        f"{indent}    has_default={f_spec.has_default!r},",
                        f"{indent}    default={f_spec.default!r},",
                        f"{indent}    max_bytes={f_spec.max_bytes!r},",
                        f"{indent}    allowed_types={f_spec.allowed_types!r},",
                        f"{indent})",
                    ]
                )
                call_args.append(f"{f_spec.name}={f_var}")

        if route_def.form_param is not None or route_def.form_fields:
            if route_def.file_params:
                handler_lines.append(f"{indent}_form_data = _multipart.field_map()")
            elif route_def.request_param is not None:
                handler_lines.append(f"{indent}_form_data = await _req_obj.form()")
            else:
                handler_lines.append(
                    f"{indent}_form_data = await Request("
                    f"scope, receive, max_body_bytes={max_body_bytes}).form()"
                )

            if route_def.form_param is not None and form_adapter_name is not None:
                f_spec = route_def.form_param
                default_form_expr = repr(f_spec.default) if f_spec.has_default else "None"
                handler_lines.extend(
                    [
                        f"{indent}if not _form_data and not {f_spec.required!r}:",
                        f"{indent}    _form_val = {default_form_expr}",
                        f"{indent}else:",
                        f"{indent}    try:",
                        (
                            f"{indent}        _form_val = "
                            f"{form_adapter_name}.validate_python(_form_data)"
                        ),
                        f"{indent}    except ValidationError as exc:",
                        (
                            f"{indent}        raise validation_http_exception("
                            "exc, source='form') from exc"
                        ),
                    ]
                )
                call_args.append(f"{f_spec.name}=_form_val")

            for ff_idx, ff_spec in enumerate(route_def.form_fields):
                ff_key = ff_spec.alias or ff_spec.name
                ff_var = f"_ff_{ff_idx}"
                handler_lines.append(f"{indent}if {ff_key!r} not in _form_data:")
                if ff_spec.required:
                    msg = repr(f"Missing required form field {ff_key!r}.")
                    err_expr = (
                        f"(FieldError(loc=('form', {ff_key!r}), message={msg}, type='missing'),)"
                    )
                    handler_lines.append(
                        f"{indent}    raise HTTPException("
                        f"422, {msg}, error_code='validation_error', errors={err_expr})"
                    )
                else:
                    default_expr = repr(ff_spec.default) if ff_spec.has_default else "None"
                    handler_lines.append(f"{indent}    {ff_var} = {default_expr}")
                handler_lines.append(f"{indent}else:")
                coerced_ff = _scalar_coercer_expr(
                    ff_spec, f"_form_data[{ff_key!r}]", location="form"
                )
                handler_lines.append(f"{indent}    {ff_var} = {coerced_ff}")
                call_args.append(f"{ff_spec.name}={ff_var}")

        if route_def.body_param is not None and body_adapter_name is not None:
            b_spec = route_def.body_param
            handler_lines.append(
                f"{indent}_raw_body = await read_request_body(receive, max_bytes={max_body_bytes})"
            )
            handler_lines.append(f"{indent}if not _raw_body:")
            if b_spec.required:
                msg = repr(f"Missing required request body for parameter {b_spec.name!r}.")
                err_expr = f"(FieldError(loc=('body',), message={msg}, type='missing'),)"
                handler_lines.append(
                    f"{indent}    raise HTTPException("
                    f"422, {msg}, error_code='validation_error', errors={err_expr})"
                )
            else:
                b_default = repr(b_spec.default) if b_spec.has_default else "None"
                handler_lines.append(f"{indent}    _body = {b_default}")
            handler_lines.extend(
                [
                    f"{indent}else:",
                    f"{indent}    try:",
                    f"{indent}        _body = {body_adapter_name}.validate_json(_raw_body)",
                    f"{indent}    except ValidationError as exc:",
                    f"{indent}        raise validation_http_exception(exc, source='body') from exc",
                ]
            )
            call_args.append(f"{b_spec.name}=_body")

        if route_needs_di:
            can_inline_di = _can_inline_route_di(route_def, di_graph)
            if can_inline_di and di_graph is not None:
                handler_lines.append(f"{indent}if not container.has_overrides:")
                handler_lines.extend(
                    _emit_route_di_inlined(
                        route_def=route_def,
                        di_graph=di_graph,
                        imports=imports,
                        handler_alias=handler_alias,
                        call_target=call_target,
                        base_call_args=call_args,
                        is_router_entry=is_router_entry,
                        indent=indent,
                    )
                )
                handler_lines.append(f"{indent}else:")
                fallback_prefix = f"{indent}    "
            else:
                fallback_prefix = indent

            handler_lines.append(
                f"{fallback_prefix}async with container.create_request_scope() as _req:"
            )
            inner = f"{fallback_prefix}    "
            fallback_call_args = list(call_args)
            tx_session_var: str | None = None
            if has_ctrl_di:
                ctrl_args: list[str] = []
                for c_idx, c_spec in enumerate(route_def.controller_di_params):
                    tok_expr = _render_type_expr(c_spec.annotation, imports)
                    c_var = f"_cdep_{c_idx}"
                    handler_lines.append(
                        f"{inner}{c_var} = cast({tok_expr}, await _req.resolve_token({tok_expr}))"
                    )
                    ctrl_args.append(f"{c_spec.name}={c_var}")
                    if (
                        route_def.transactional
                        and route_def.transactional_session_source == "controller"
                        and c_spec.name == route_def.transactional_session_param
                    ):
                        tx_session_var = c_var
                handler_lines.append(f"{inner}_ctrl_inst = {handler_alias}({', '.join(ctrl_args)})")

            for d_idx, d_spec in enumerate(route_def.di_params):
                tok_expr = _render_type_expr(d_spec.annotation, imports)
                d_var = f"_dep_{d_idx}"
                handler_lines.append(
                    f"{inner}{d_var} = cast({tok_expr}, await _req.resolve_token({tok_expr}))"
                )
                fallback_call_args.append(f"{d_spec.name}={d_var}")
                if (
                    route_def.transactional
                    and route_def.transactional_session_source == "handler"
                    and d_spec.name == route_def.transactional_session_param
                ):
                    tx_session_var = d_var

            joined_args = ", ".join(fallback_call_args)
            if route_def.transactional and tx_session_var is not None:
                handler_lines.append(f"{inner}async with transaction({tx_session_var}):")
                handler_lines.append(
                    f"{inner}    _result = await cast("
                    f"'Awaitable[object]', {call_target}({joined_args}))"
                )
            elif route_def.is_async:
                handler_lines.append(
                    f"{inner}_result = await cast("
                    f"'Awaitable[object]', {call_target}({joined_args}))"
                )
            else:
                handler_lines.append(
                    f"{inner}_result = await asyncio.to_thread({call_target}"
                    + (f", {joined_args}" if joined_args else "")
                    + ")"
                )
            if is_python_html_route:
                if returns_response:
                    handler_lines.append(
                        f"{indent}await cast('Response', _result)(scope, receive, send)"
                    )
                elif returns_safe_html:
                    handler_lines.append(
                        f"{indent}await send_html_bytes("
                        f"send, {route_def.status_code}, "
                        f"cast(SafeHTML, _result).value.encode('utf-8'))"
                    )
                else:
                    handler_lines.append(
                        f"{indent}await dispatch_python_html_result("
                        f"_result, scope, receive, send, {route_def.status_code})"
                    )
            elif is_template_route:
                handler_lines.append(
                    f"{indent}await _TEMPLATE_ENGINE.render("
                    f"_result, scope=scope, receive=receive, send=send, "
                    f"status_code={route_def.status_code})"
                )
            elif is_react_route:
                handler_lines.append(
                    f"{indent}await _REACT_RENDERER.render("
                    f"_result, scope=scope, receive=receive, send=send, "
                    f"status_code={route_def.status_code})"
                )
            elif is_dynamic_ssg_route:
                handler_lines.append(
                    f"{indent}await _DYNAMIC_SSG_ENGINE.render("
                    f"_result, scope=scope, receive=receive, send=send, "
                    f"status_code={route_def.status_code})"
                )
            elif returns_response or resp_adapter_name is None:
                handler_lines.append(
                    f"{indent}await cast('Response', _result)(scope, receive, send)"
                )
            else:
                handler_lines.extend(
                    [
                        f"{indent}if isinstance(_result, Response):",
                        f"{indent}    await _result(scope, receive, send)",
                        f"{indent}    return",
                        f"{indent}_encoded = {resp_adapter_name}.dump_json(_result)",
                        f"{indent}await send_json_bytes(send, {route_def.status_code}, _encoded)",
                    ]
                )
            handler_lines.append("")
        else:
            joined_args = ", ".join(call_args)
            if route_def.is_async:
                if is_router_entry:
                    handler_lines.append(
                        f"{indent}_result = await cast('Awaitable[object]', "
                        f"{call_target}({joined_args}))"
                    )
                else:
                    handler_lines.append(f"{indent}_result = await {call_target}({joined_args})")
            else:
                handler_lines.append(
                    f"{indent}_result = await asyncio.to_thread({call_target}"
                    + (f", {joined_args}" if joined_args else "")
                    + ")"
                )
            if is_python_html_route:
                if returns_response:
                    handler_lines.extend(
                        [
                            f"{indent}await cast('Response', _result)(scope, receive, send)",
                            "",
                        ]
                    )
                elif returns_safe_html:
                    handler_lines.extend(
                        [
                            f"{indent}await send_html_bytes("
                            f"send, {route_def.status_code}, "
                            f"cast(SafeHTML, _result).value.encode('utf-8'))",
                            "",
                        ]
                    )
                else:
                    handler_lines.extend(
                        [
                            f"{indent}await dispatch_python_html_result("
                            f"_result, scope, receive, send, {route_def.status_code})",
                            "",
                        ]
                    )
            elif is_template_route:
                handler_lines.extend(
                    [
                        f"{indent}await _TEMPLATE_ENGINE.render("
                        f"_result, scope=scope, receive=receive, send=send, "
                        f"status_code={route_def.status_code})",
                        "",
                    ]
                )
            elif is_react_route:
                handler_lines.extend(
                    [
                        f"{indent}await _REACT_RENDERER.render("
                        f"_result, scope=scope, receive=receive, send=send, "
                        f"status_code={route_def.status_code})",
                        "",
                    ]
                )
            elif is_dynamic_ssg_route:
                handler_lines.extend(
                    [
                        f"{indent}await _DYNAMIC_SSG_ENGINE.render("
                        f"_result, scope=scope, receive=receive, send=send, "
                        f"status_code={route_def.status_code})",
                        "",
                    ]
                )
            elif returns_response or resp_adapter_name is None:
                handler_lines.extend(
                    [
                        f"{indent}await cast('Response', _result)(scope, receive, send)",
                        "",
                    ]
                )
            else:
                handler_lines.extend(
                    [
                        f"{indent}if isinstance(_result, Response):",
                        f"{indent}    await _result(scope, receive, send)",
                        f"{indent}    return",
                        f"{indent}_encoded = {resp_adapter_name}.dump_json(_result)",
                        f"{indent}await send_json_bytes(send, {route_def.status_code}, _encoded)",
                        "",
                    ]
                )

        matcher_indent = "    " if uses_matcher_builder else ""
        current_fn = fn_name

        if route_def.server_cache is not None:
            cache_var = f"_ROUTE_CACHE_{idx}"
            cache_meta = route_def.server_cache
            key_ok = (
                cache_meta.key is None
                or isinstance(cache_meta.key, str)
                or _is_top_level_symbol(cache_meta.key)
            )
            cond_ok = cache_meta.condition is None or _is_top_level_symbol(cache_meta.condition)
            if key_ok and cond_ok:
                if cache_meta.key is None or isinstance(cache_meta.key, str):
                    key_expr = repr(cache_meta.key)
                else:
                    assert cache_meta.key is not None
                    key_expr = imports.add(cache_meta.key.__module__, cache_meta.key.__qualname__)
                if cache_meta.condition is None:
                    cond_expr = "None"
                else:
                    cond_expr = imports.add(
                        cache_meta.condition.__module__,
                        cache_meta.condition.__qualname__,
                    )
                adapter_lines.extend(
                    [
                        f"{cache_var} = ServerCacheMetadata(",
                        f"    ttl={cache_meta.ttl!r},",
                        f"    key={key_expr},",
                        f"    vary={cache_meta.vary!r},",
                        f"    namespace={cache_meta.namespace!r},",
                        f"    condition={cond_expr},",
                        ")",
                    ]
                )
            elif (
                route_def.router_module is not None
                and route_def.router_name is not None
                and route_def.router_entry_index is not None
            ):
                router_cache_alias = imports.add(route_def.router_module, route_def.router_name)
                adapter_lines.append(
                    f"{cache_var}: ServerCacheMetadata = "
                    "resolve_server_cache_metadata_from_target("
                    f"{router_cache_alias}.entry_handler({route_def.router_entry_index}))"
                )
            elif route_def.controller_cls is not None:
                adapter_lines.append(
                    f"{cache_var}: ServerCacheMetadata = "
                    "resolve_server_cache_metadata_from_target("
                    f"{handler_alias}, is_controller=True, "
                    f"method_name={route_def.handler.__name__!r})"
                )
            else:
                adapter_lines.append(
                    f"{cache_var}: ServerCacheMetadata = "
                    "resolve_server_cache_metadata_from_target("
                    f"{handler_alias})"
                )

            cached_fn = f"_cached_route_{idx}"
            default_ns = f"{route_def.handler_module}.{route_def.handler_qualname}"
            matcher_lines.extend(
                [
                    f"{matcher_indent}{cached_fn} = wrap_route_handler_with_cache(",
                    f"{matcher_indent}    {current_fn},",
                    f"{matcher_indent}    {cache_var},",
                    f"{matcher_indent}    cache_backend,",
                    f"{matcher_indent}    cache_config,",
                    f"{matcher_indent}    default_namespace={default_ns!r},",
                    f"{matcher_indent})",
                ]
            )
            current_fn = cached_fn

        if route_csrf_active:
            csrf_fn = f"_csrf_route_{idx}"
            csrf_cfg_expr = "_DEFAULT_CSRF" if has_app_csrf else "_ROUTE_CSRF_DEFAULT"
            matcher_lines.extend(
                [
                    f"{matcher_indent}{csrf_fn} = wrap_route_handler_with_csrf(",
                    f"{matcher_indent}    {current_fn},",
                    f"{matcher_indent}    {csrf_cfg_expr},",
                    f"{matcher_indent}    max_body_bytes={max_body_bytes!r},",
                    f"{matcher_indent}    render_mode={effective_mode!r},",
                    f"{matcher_indent}    set_render_mode={route_sets_render_ctx!r},",
                    f"{matcher_indent})",
                ]
            )
            current_fn = csrf_fn

        if route_def.rate_limits:
            rl_var = f"_ROUTE_RL_{idx}"
            all_rl_keys_importable = all(
                isinstance(rule.key, str) or _is_top_level_symbol(rule.key)
                for rule in route_def.rate_limits
            )
            if all_rl_keys_importable:
                adapter_lines.append(f"{rl_var}: tuple[RateLimitMetadata, ...] = (")
                for rule in route_def.rate_limits:
                    if isinstance(rule.key, str):
                        rl_key_expr = repr(rule.key)
                    else:
                        rl_key_expr = imports.add(rule.key.__module__, rule.key.__qualname__)
                    adapter_lines.append(
                        f"    RateLimitMetadata("
                        f"requests={rule.requests!r}, "
                        f"window_seconds={rule.window_seconds!r}, "
                        f"key={rl_key_expr}, "
                        f"scope_name={rule.scope_name!r}),"
                    )
                adapter_lines.append(")")
            elif (
                route_def.router_module is not None
                and route_def.router_name is not None
                and route_def.router_entry_index is not None
            ):
                router_rl_alias = imports.add(route_def.router_module, route_def.router_name)
                adapter_lines.append(
                    f"{rl_var}: tuple[RateLimitMetadata, ...] = "
                    "resolve_rate_limit_metadata_from_target("
                    f"{router_rl_alias}.entry_handler({route_def.router_entry_index}))"
                )
            elif route_def.controller_cls is not None:
                adapter_lines.append(
                    f"{rl_var}: tuple[RateLimitMetadata, ...] = "
                    "resolve_rate_limit_metadata_from_target("
                    f"{handler_alias}, is_controller=True, "
                    f"method_name={route_def.handler.__name__!r})"
                )
            else:
                adapter_lines.append(
                    f"{rl_var}: tuple[RateLimitMetadata, ...] = "
                    "resolve_rate_limit_metadata_from_target("
                    f"{handler_alias})"
                )

            rl_fn = f"_rl_route_{idx}"
            default_rl_scope = f"{route_def.method}:{route_def.normalized_path}"
            matcher_lines.extend(
                [
                    f"{matcher_indent}{rl_fn} = wrap_route_handler_with_rate_limit(",
                    f"{matcher_indent}    {current_fn},",
                    f"{matcher_indent}    {rl_var},",
                    f"{matcher_indent}    rate_limit_backend,",
                    f"{matcher_indent}    rate_limit_config,",
                    f"{matcher_indent}    default_scope={default_rl_scope!r},",
                    f"{matcher_indent}    render_mode={effective_mode!r},",
                    f"{matcher_indent}    set_render_mode={route_sets_render_ctx!r},",
                    f"{matcher_indent})",
                ]
            )
            current_fn = rl_fn

        if route_needs_outer_auth:
            assert effective_auth is not None
            auth_fn = f"_auth_route_{idx}"
            matcher_lines.extend(
                [
                    f"{matcher_indent}{auth_fn} = wrap_route_handler_with_auth(",
                    f"{matcher_indent}    {current_fn},",
                    f"{matcher_indent}    {effective_auth.scopes!r},",
                    f"{matcher_indent}    www_authenticate={effective_auth.www_authenticate!r},",
                    f"{matcher_indent}    render_mode={effective_mode!r},",
                    f"{matcher_indent}    set_render_mode={route_sets_render_ctx!r},",
                    f"{matcher_indent})",
                ]
            )
            current_fn = auth_fn

        if route_def.middlewares:
            mw_var = f"_ROUTE_MW_{idx}"
            if (
                route_def.router_module is not None
                and route_def.router_name is not None
                and route_def.router_entry_index is not None
            ):
                router_mw_alias = imports.add(route_def.router_module, route_def.router_name)
                adapter_lines.append(
                    f"{mw_var}: tuple[Middleware, ...] = "
                    f"{router_mw_alias}.entry_middlewares({route_def.router_entry_index})"
                )
            elif all(
                isinstance(getattr(mw, "__module__", None), str)
                and isinstance(getattr(mw, "__qualname__", None), str)
                and "<locals>" not in str(getattr(mw, "__qualname__", ""))
                and "." not in str(getattr(mw, "__qualname__", ""))
                for mw in route_def.middlewares
            ):
                mw_syms = [
                    imports.add(
                        mw.__module__,
                        mw.__qualname__,
                    )
                    for mw in route_def.middlewares
                ]
                adapter_lines.append(f"{mw_var}: tuple[Middleware, ...] = ({', '.join(mw_syms)},)")
            elif route_def.controller_cls is not None:
                adapter_lines.append(
                    f"{mw_var}: tuple[Middleware, ...] = resolve_route_middlewares_from_targets("
                    f"{handler_alias}, is_controller=True, "
                    f"method_name={route_def.handler.__name__!r}, "
                    f"route_method={route_def.method!r}, route_path={route_def.path!r})"
                )
            else:
                adapter_lines.append(
                    f"{mw_var}: tuple[Middleware, ...] = resolve_route_middlewares_from_targets("
                    f"{handler_alias}, "
                    f"route_method={route_def.method!r}, route_path={route_def.path!r})"
                )

            wrapped_fn = f"_wrapped_route_{idx}"
            matcher_lines.extend(
                [
                    f"{matcher_indent}{wrapped_fn} = wrap_route_handler_with_middlewares(",
                    f"{matcher_indent}    {current_fn},",
                    f"{matcher_indent}    {mw_var},",
                    f"{matcher_indent}    render_mode={effective_mode!r},",
                    f"{matcher_indent}    set_render_mode={route_sets_render_ctx!r},",
                    f"{matcher_indent})",
                ]
            )
            current_fn = wrapped_fn

        matcher_lines.append(
            f"{matcher_indent}matcher.add("
            f"{route_def.method!r}, {route_def.normalized_path!r}, {current_fn})"
        )

    if ssg_pages:
        ssg_fn_indent = "    " if uses_matcher_builder else ""
        ssg_body_indent = "        " if uses_matcher_builder else "    "
        adapter_lines.append("_SSG_STATIC_FILES: tuple[Path, ...] = (")
        for rec in ssg_pages:
            adapter_lines.append(f"    Path({Path(rec.file_path).as_posix()!r}),")
        adapter_lines.append(")")
        for ssg_idx, rec in enumerate(ssg_pages):
            ssg_fn = f"_ssg_route_{ssg_idx}"
            extra_hdrs = ssg_extra_headers_list[ssg_idx]
            if extra_hdrs:
                adapter_lines.append(
                    f"_SSG_HEADERS_{ssg_idx}: tuple[ASGIHeader, ...] = {extra_hdrs!r}"
                )
            handler_lines.extend(
                [
                    f"{ssg_fn_indent}async def {ssg_fn}(",
                    f"{ssg_body_indent}scope: HTTPScope,",
                    f"{ssg_body_indent}receive: Receive,",
                    f"{ssg_body_indent}send: Send,",
                    f"{ssg_body_indent}path_params: dict[str, str],",
                    f"{ssg_fn_indent}) -> None:",
                    f"{ssg_body_indent}del receive, path_params",
                    f"{ssg_body_indent}set_active_render_mode('ssg')",
                    *(
                        [
                            f"{ssg_body_indent}send = wrap_send_with_default_headers("
                            f"send, _SSG_HEADERS_{ssg_idx})"
                        ]
                        if extra_hdrs
                        else []
                    ),
                    f"{ssg_body_indent}await serve_static_file(",
                    f"{ssg_body_indent}    _SSG_STATIC_FILES[{ssg_idx}],",
                    f"{ssg_body_indent}    scope,",
                    f"{ssg_body_indent}    send,",
                    f"{ssg_body_indent}    cache_control={ssg_cache_control_list[ssg_idx]!r},",
                    f"{ssg_body_indent})",
                    "",
                ]
            )
            matcher_lines.append(
                f"{'    ' if uses_matcher_builder else ''}"
                f"matcher.add('GET', {rec.url_path!r}, {ssg_fn})"
            )

    app_option_lines: list[str] = []
    shetab_ctor_extra_args: list[str] = []
    if effective_require_auth:
        shetab_ctor_extra_args.append("require_auth_by_default=True")
    if app_settings is not None:
        if app_settings.cors is not None:
            cors_cfg = app_settings.cors
            app_option_lines.extend(
                [
                    "_DEFAULT_CORS = CORSConfig(",
                    f"    allow_origins={cors_cfg.allow_origins!r},",
                    f"    allow_methods={cors_cfg.allow_methods!r},",
                    f"    allow_headers={cors_cfg.allow_headers!r},",
                    f"    expose_headers={cors_cfg.expose_headers!r},",
                    f"    allow_credentials={cors_cfg.allow_credentials!r},",
                    f"    max_age={cors_cfg.max_age!r},",
                    ")",
                ]
            )
            shetab_ctor_extra_args.append("cors=_DEFAULT_CORS")
        if app_settings.security_headers is not None:
            sec_cfg = app_settings.security_headers
            app_option_lines.extend(
                [
                    "_DEFAULT_SECURITY_HEADERS = SecurityHeadersConfig(",
                    f"    x_content_type_options={sec_cfg.x_content_type_options!r},",
                    f"    x_frame_options={sec_cfg.x_frame_options!r},",
                    f"    referrer_policy={sec_cfg.referrer_policy!r},",
                    f"    strict_transport_security={sec_cfg.strict_transport_security!r},",
                    f"    content_security_policy={sec_cfg.content_security_policy!r},",
                    ")",
                ]
            )
            shetab_ctor_extra_args.append("security_headers=_DEFAULT_SECURITY_HEADERS")
        if app_settings.middlewares:
            mw_exprs: list[str] = []
            for mw_ref in app_settings.middlewares:
                if (
                    mw_ref.app_module is not None
                    and mw_ref.app_attr is not None
                    and mw_ref.app_index is not None
                ):
                    app_sym = imports.add(mw_ref.app_module, mw_ref.app_attr)
                    mw_exprs.append(f"{app_sym}.middlewares[{mw_ref.app_index}]")
                else:
                    mw_sym = imports.add(mw_ref.module, mw_ref.qualname)
                    mw_exprs.append(mw_sym)
            app_option_lines.append("_DEFAULT_MIDDLEWARES: tuple[Middleware, ...] = (")
            for expr in mw_exprs:
                app_option_lines.append(f"    {expr},")
            app_option_lines.append(")")
            shetab_ctor_extra_args.append("middlewares=_DEFAULT_MIDDLEWARES")
        if app_settings.csrf is not None:
            c_cfg = app_settings.csrf
            app_option_lines.extend(
                [
                    "_DEFAULT_CSRF = CSRFConfig(",
                    f"    cookie_name={c_cfg.cookie_name!r},",
                    f"    header_name={c_cfg.header_name!r},",
                    f"    form_field={c_cfg.form_field!r},",
                    f"    cookie_path={c_cfg.cookie_path!r},",
                    f"    cookie_domain={c_cfg.cookie_domain!r},",
                    f"    cookie_secure={c_cfg.cookie_secure!r},",
                    f"    cookie_httponly={c_cfg.cookie_httponly!r},",
                    f"    cookie_samesite={c_cfg.cookie_samesite!r},",
                    f"    cookie_max_age={c_cfg.cookie_max_age!r},",
                    f"    exempt_methods={c_cfg.exempt_methods!r},",
                    f"    token_bytes={c_cfg.token_bytes!r},",
                    ")",
                ]
            )
            shetab_ctor_extra_args.append("csrf=_DEFAULT_CSRF")
    if needs_standalone_csrf_default:
        app_option_lines.append("_ROUTE_CSRF_DEFAULT = CSRFConfig()")
    if has_rendering_config:
        app_option_lines.append(
            f"_DEFAULT_RENDERING = RenderingConfig(default_mode={default_render_mode!r})"
        )
        shetab_ctor_extra_args.append("rendering=_DEFAULT_RENDERING")
    if has_static_mounts:
        app_option_lines.append("_DEFAULT_STATIC_MOUNTS: tuple[StaticMount, ...] = (")
        for mount in combined_static_mounts:
            rel_dir = Path(mount.directory).as_posix()
            app_option_lines.extend(
                [
                    "    StaticMount(",
                    f"        url_prefix={mount.url_prefix!r},",
                    f"        directory={rel_dir!r},",
                    f"        html={mount.html!r},",
                    f"        cache_control={mount.cache_control!r},",
                    f"        immutable={mount.immutable!r},",
                    "    ),",
                ]
            )
        app_option_lines.append(")")
        app_option_lines.append("_STATIC_RESPONDER = StaticFileResponder(_DEFAULT_STATIC_MOUNTS)")
        shetab_ctor_extra_args.append("static_mounts=_DEFAULT_STATIC_MOUNTS")
    if resolved_images is not None:
        rel_src_dirs = tuple(Path(d).as_posix() for d in resolved_images.source_dirs)
        rel_cache_dir = Path(resolved_images.cache_dir).as_posix()
        app_option_lines.extend(
            [
                "_DEFAULT_IMAGES = ImageConfig(",
                f"    endpoint={resolved_images.endpoint!r},",
                f"    source_dirs={rel_src_dirs!r},",
                f"    cache_dir={rel_cache_dir!r},",
                f"    device_sizes={resolved_images.device_sizes!r},",
                f"    image_sizes={resolved_images.image_sizes!r},",
                f"    formats={resolved_images.formats!r},",
                f"    default_quality={resolved_images.default_quality!r},",
                f"    minimum_cache_ttl={resolved_images.minimum_cache_ttl!r},",
                f"    dangerously_allow_svg={resolved_images.dangerously_allow_svg!r},",
                f"    content_security_policy={resolved_images.content_security_policy!r},",
                f"    max_source_bytes={resolved_images.max_source_bytes!r},",
                f"    max_pixels={resolved_images.max_pixels!r},",
                f"    unoptimized={resolved_images.unoptimized!r},",
                "    remote_patterns=(",
                *[
                    f"        RemoteImagePattern("
                    f"hostname={rp.hostname!r}, protocol={rp.protocol!r}, "
                    f"port={rp.port!r}, pathname={rp.pathname!r}),"
                    for rp in resolved_images.remote_patterns
                ],
                "    ),",
                ")",
                "_IMAGE_RESPONDER = ImageOptimizerResponder(_DEFAULT_IMAGES)",
                (
                    f"_IMAGE_MANIFEST = ImageManifest.from_file({image_manifest_path!r})"
                    if image_manifest_path is not None
                    else "_IMAGE_MANIFEST = ImageManifest()"
                ),
            ]
        )
        shetab_ctor_extra_args.append("images=_DEFAULT_IMAGES")
    if resolved_templates is not None:
        rel_dirs = tuple(Path(d).as_posix() for d in resolved_templates.directories)
        rel_compiled = (
            Path(compiled_templates_dir).as_posix()
            if compiled_templates_dir is not None
            else (
                Path(resolved_templates.compiled_dir).as_posix()
                if resolved_templates.compiled_dir is not None
                else None
            )
        )
        tpl_img_args = (
            ", images_config=_DEFAULT_IMAGES, image_manifest=_IMAGE_MANIFEST"
            if resolved_images is not None
            else ""
        )
        app_option_lines.extend(
            [
                "_DEFAULT_TEMPLATES = TemplateConfig(",
                f"    directories={rel_dirs!r},",
                f"    autoescape={resolved_templates.autoescape!r},",
                f"    strict_undefined={resolved_templates.strict_undefined!r},",
                "    auto_reload=False,",
                f"    compiled_dir={rel_compiled!r},",
                ")",
                f"_TEMPLATE_ENGINE = JinjaTemplateEngine(_DEFAULT_TEMPLATES{tpl_img_args})",
            ]
        )
        shetab_ctor_extra_args.append("templates=_DEFAULT_TEMPLATES")
    if resolved_react is not None and has_runtime_react:
        app_option_lines.extend(
            [
                "_DEFAULT_REACT = ReactConfig(",
                f"    frontend_dir={Path(resolved_react.frontend_dir).as_posix()!r},",
                f"    pages_dir={Path(resolved_react.pages_dir).as_posix()!r},",
                f"    assets_url_prefix={resolved_react.assets_url_prefix!r},",
                f"    assets_dir={Path(resolved_react.assets_dir).as_posix()!r},",
                f"    ssr_dir={Path(resolved_react.ssr_dir).as_posix()!r},",
                f"    ssr_workers={resolved_react.ssr_workers!r},",
                f"    ssr_timeout_seconds={resolved_react.ssr_timeout_seconds!r},",
                f"    node_executable={resolved_react.node_executable!r},",
                f"    title={resolved_react.title!r},",
                f"    file_routing={resolved_react.file_routing!r},",
                f"    router={resolved_react.router!r},",
                f"    route_prefix={resolved_react.route_prefix!r},",
                ")",
                "_REACT_POOL = NodeSSRPool(_DEFAULT_REACT)",
                "_REACT_RENDERER = ReactRenderer(_DEFAULT_REACT, pool=_REACT_POOL)",
            ]
        )
        shetab_ctor_extra_args.append("react=_DEFAULT_REACT")
    if has_dynamic_ssg_routes:
        app_option_lines.append("_SSG_RENDER_REGISTRY = RenderRegistry()")
        if resolved_templates is not None:
            app_option_lines.append("_SSG_RENDER_REGISTRY.register('template', _TEMPLATE_ENGINE)")
        if resolved_react is not None and has_runtime_react:
            app_option_lines.append("_SSG_RENDER_REGISTRY.register('react', _REACT_RENDERER)")
        app_option_lines.append(
            "_DYNAMIC_SSG_ENGINE = DynamicSSGEngine(render_registry=_SSG_RENDER_REGISTRY)"
        )

    sorted_startup_hooks = sort_lifecycle_hooks(startup_hooks, phase="startup")
    sorted_shutdown_hooks = sort_lifecycle_hooks(shutdown_hooks, phase="shutdown")
    startup_hook_syms = [imports.add(h.__module__, h.__qualname__) for h in sorted_startup_hooks]
    shutdown_hook_syms = [
        imports.add(h.__module__, h.__qualname__) for h in reversed(sorted_shutdown_hooks)
    ]

    lines.extend(imports.render_imports())
    lines.append("")
    if app_option_lines:
        lines.extend(app_option_lines)
        lines.append("")
    lines.extend(adapter_lines)
    lines.append("")
    if controller_lines:
        lines.extend(controller_lines)
        lines.append("")

    extra_kwargs_multiline = [f"        {arg}," for arg in shetab_ctor_extra_args]

    default_cfg_kwargs: list[str] = []
    if effective_require_auth:
        default_cfg_kwargs.append("require_auth_by_default=True")
    if effective_trusted_proxies:
        default_cfg_kwargs.append(f"trusted_proxies={effective_trusted_proxies!r}")
    resolved_cfg_default_expr = f"ShetabConfig({', '.join(default_cfg_kwargs)})"

    if not uses_matcher_builder:
        lines.extend(handler_lines)
        lines.append("matcher: RouteMatcher[_RouteHandler] = RouteMatcher()")
        lines.extend(matcher_lines)
        lines.extend(
            [
                "",
                "async def _compiled_http_handler(",
                "    scope: HTTPScope,",
                "    receive: Receive,",
                "    send: Send,",
                ") -> None:",
                "    direct = matcher.match_static(scope['method'], scope['path'])",
                "    if direct is not None:",
                (
                    "        target_send = "
                    "suppress_body_send(send) if scope['method'] == 'HEAD' else send"
                ),
                "        await direct(scope, receive, target_send, _EMPTY_PATH_PARAMS)",
                "        return",
                "    match = matcher.match(scope['method'], scope['path'])",
                "    if match.status == 'matched' and match.target is not None:",
                (
                    "        target_send = "
                    "suppress_body_send(send) if scope['method'] == 'HEAD' else send"
                ),
                "        await match.target(scope, receive, target_send, match.path_params)",
                "        return",
                "    if match.status == 'method_not_allowed':",
                "        raise HTTPException(",
                "            405,",
                "            f\"Method {scope['method']} not allowed for {scope['path']!r}.\",",
                '            headers={"Allow": ", ".join(match.allowed_methods)},',
                '            error_code="method_not_allowed",',
                "        )",
                *(
                    [
                        "    if await _IMAGE_RESPONDER.try_serve(scope, receive, send):",
                        "        return",
                    ]
                    if resolved_images is not None
                    else []
                ),
                *(
                    [
                        "    if await _STATIC_RESPONDER.try_serve(scope, receive, send):",
                        "        return",
                    ]
                    if has_static_mounts
                    else []
                ),
                "    raise HTTPException(404, 'Not Found', error_code='not_found')",
                "",
                "",
                "def create_compiled_app(",
                "    config: ShetabConfig | None = None,",
                "    *,",
                "    cache_config: CacheConfig | None = None,",
                "    cache_backend: CacheBackend | None = None,",
                "    rate_limit_config: RateLimitConfig | None = None,",
                "    rate_limit_backend: RateLimitBackend | None = None,",
                "    storage_config: StorageConfig | None = None,",
                "    storage_backend: StorageBackend | None = None,",
                ") -> Shetab:",
                '    """Instantiate a Shetab application backed by precompiled AOT handlers."""',
                *(
                    [
                        "    resolved_config = (",
                        f"        config if config is not None else {resolved_cfg_default_expr}",
                        "    )",
                    ]
                    if default_cfg_kwargs
                    else ["    resolved_config = config"]
                ),
                "    resolved_cache_config = (",
                "        cache_config if cache_config is not None else CacheConfig()",
                "    )",
                "    resolved_cache_backend = (",
                "        cache_backend",
                "        if cache_backend is not None",
                "        else create_cache_backend(resolved_cache_config)",
                "    )",
                "    resolved_rl_config = (",
                "        rate_limit_config if rate_limit_config is not None else RateLimitConfig()",
                "    )",
                "    resolved_rl_backend = (",
                "        rate_limit_backend",
                "        if rate_limit_backend is not None",
                "        else create_rate_limit_backend(",
                "            resolved_rl_config, cache_backend=resolved_cache_backend",
                "        )",
                "    )",
                "    resolved_storage_config = (",
                "        storage_config if storage_config is not None else StorageConfig()",
                "    )",
                "    resolved_storage_backend = (",
                "        storage_backend",
                "        if storage_backend is not None",
                "        else create_storage_backend(resolved_storage_config)",
                "    )",
                "    compiled_app = Shetab(",
                "        config=resolved_config,",
                "        http_handler=_compiled_http_handler,",
                "        cache=resolved_cache_config,",
                "        cache_backend=resolved_cache_backend,",
                "        rate_limit=resolved_rl_config,",
                "        rate_limit_backend=resolved_rl_backend,",
                "        storage=resolved_storage_config,",
                "        storage_backend=resolved_storage_backend,",
                *extra_kwargs_multiline,
                "    )",
                *(
                    [
                        "    compiled_app.on_startup(_REACT_POOL.startup)",
                        "    compiled_app.on_shutdown(_REACT_POOL.shutdown)",
                    ]
                    if resolved_react is not None and has_runtime_react
                    else []
                ),
                *[f"    compiled_app.on_startup({sym})" for sym in startup_hook_syms],
                *[f"    compiled_app.on_shutdown({sym})" for sym in shutdown_hook_syms],
                "    return compiled_app",
                "",
                "",
                "app = create_compiled_app()",
                "",
            ]
        )
    else:
        if has_di:
            lines.extend(di_lines)
        matcher_params_list: list[str] = []
        matcher_args_list: list[str] = []
        if has_di:
            matcher_params_list.append("container: DIContainer")
            matcher_args_list.append("container")
        if has_cached_routes:
            matcher_params_list.extend(["cache_config: CacheConfig", "cache_backend: CacheBackend"])
            matcher_args_list.extend(["resolved_cache_config", "resolved_cache_backend"])
        if has_rate_limited_routes:
            matcher_params_list.extend(
                [
                    "rate_limit_config: RateLimitConfig",
                    "rate_limit_backend: RateLimitBackend",
                ]
            )
            matcher_args_list.extend(["resolved_rl_config", "resolved_rl_backend"])
        matcher_sig = ", ".join(matcher_params_list)
        matcher_call_args = ", ".join(matcher_args_list)
        lines.extend(
            [
                f"def _build_matcher({matcher_sig}) -> RouteMatcher[_RouteHandler]:",
                "    matcher: RouteMatcher[_RouteHandler] = RouteMatcher()",
            ]
        )
        lines.extend(handler_lines)
        lines.extend(matcher_lines)
        lines.extend(
            [
                "    return matcher",
                "",
                "",
                "def create_compiled_app(",
                "    config: ShetabConfig | None = None,",
                "    *,",
                "    cache_config: CacheConfig | None = None,",
                "    cache_backend: CacheBackend | None = None,",
                "    rate_limit_config: RateLimitConfig | None = None,",
                "    rate_limit_backend: RateLimitBackend | None = None,",
                "    storage_config: StorageConfig | None = None,",
                "    storage_backend: StorageBackend | None = None,",
                ") -> Shetab:",
                '    """Instantiate a Shetab app backed by precompiled AOT handlers."""',
                "    resolved_config = (",
                f"        config if config is not None else {resolved_cfg_default_expr}",
                "    )",
                "    resolved_cache_config = (",
                "        cache_config if cache_config is not None else CacheConfig()",
                "    )",
                "    resolved_cache_backend = (",
                "        cache_backend",
                "        if cache_backend is not None",
                "        else create_cache_backend(resolved_cache_config)",
                "    )",
                "    resolved_rl_config = (",
                "        rate_limit_config if rate_limit_config is not None else RateLimitConfig()",
                "    )",
                "    resolved_rl_backend = (",
                "        rate_limit_backend",
                "        if rate_limit_backend is not None",
                "        else create_rate_limit_backend(",
                "            resolved_rl_config, cache_backend=resolved_cache_backend",
                "        )",
                "    )",
                "    resolved_storage_config = (",
                "        storage_config if storage_config is not None else StorageConfig()",
                "    )",
                "    resolved_storage_backend = (",
                "        storage_backend",
                "        if storage_backend is not None",
                "        else create_storage_backend(resolved_storage_config)",
                "    )",
                *(
                    [
                        "    container = DIContainer(",
                        "        _build_di_graph(",
                        "            resolved_config,",
                        "            resolved_cache_config,",
                        "            resolved_cache_backend,",
                        "            resolved_rl_config,",
                        "            resolved_rl_backend,",
                        "            resolved_storage_config,",
                        "            resolved_storage_backend,",
                        "        )",
                        "    )",
                    ]
                    if has_di
                    else []
                ),
                f"    matcher = _build_matcher({matcher_call_args})",
                "",
                "    async def _compiled_http_handler(",
                "        scope: HTTPScope,",
                "        receive: Receive,",
                "        send: Send,",
                "    ) -> None:",
                "        direct = matcher.match_static(scope['method'], scope['path'])",
                "        if direct is not None:",
                (
                    "            target_send = "
                    "suppress_body_send(send) if scope['method'] == 'HEAD' else send"
                ),
                "            await direct(scope, receive, target_send, _EMPTY_PATH_PARAMS)",
                "            return",
                "        match = matcher.match(scope['method'], scope['path'])",
                "        if match.status == 'matched' and match.target is not None:",
                (
                    "            target_send = "
                    "suppress_body_send(send) if scope['method'] == 'HEAD' else send"
                ),
                "            await match.target(scope, receive, target_send, match.path_params)",
                "            return",
                "        if match.status == 'method_not_allowed':",
                "            raise HTTPException(",
                "                405,",
                "                f\"Method {scope['method']} not allowed for {scope['path']!r}.\",",
                '                headers={"Allow": ", ".join(match.allowed_methods)},',
                '                error_code="method_not_allowed",',
                "            )",
                *(
                    [
                        "        if await _IMAGE_RESPONDER.try_serve(scope, receive, send):",
                        "            return",
                    ]
                    if resolved_images is not None
                    else []
                ),
                *(
                    [
                        "        if await _STATIC_RESPONDER.try_serve(scope, receive, send):",
                        "            return",
                    ]
                    if has_static_mounts
                    else []
                ),
                "        raise HTTPException(404, 'Not Found', error_code='not_found')",
                "",
                "    compiled_app = Shetab(",
                "        config=resolved_config,",
                "        http_handler=_compiled_http_handler,",
                *(["        container=container,"] if has_di else []),
                "        cache=resolved_cache_config,",
                "        cache_backend=resolved_cache_backend,",
                "        rate_limit=resolved_rl_config,",
                "        rate_limit_backend=resolved_rl_backend,",
                "        storage=resolved_storage_config,",
                "        storage_backend=resolved_storage_backend,",
                *extra_kwargs_multiline,
                "    )",
                *(
                    [
                        "    compiled_app.on_startup(_REACT_POOL.startup)",
                        "    compiled_app.on_shutdown(_REACT_POOL.shutdown)",
                    ]
                    if resolved_react is not None and has_runtime_react
                    else []
                ),
                *[f"    compiled_app.on_startup({sym})" for sym in startup_hook_syms],
                *[f"    compiled_app.on_shutdown({sym})" for sym in shutdown_hook_syms],
                "    return compiled_app",
                "",
                "",
                "app = create_compiled_app()",
                "",
            ]
        )

    return "\n".join(lines)


def coerce_int(raw: str, param_name: str, *, location: str = "param") -> int:
    """Parse an integer query or path string strictly."""
    try:
        return int(raw)
    except ValueError as exc:
        msg = f"Invalid integer value {raw!r} for parameter {param_name!r}."
        raise HTTPException(
            422,
            msg,
            error_code="validation_error",
            errors=(FieldError(loc=(location, param_name), message=msg, type="int_parsing"),),
        ) from exc


def coerce_float(raw: str, param_name: str, *, location: str = "param") -> float:
    """Parse a float query or path string strictly."""
    try:
        return float(raw)
    except ValueError as exc:
        msg = f"Invalid float value {raw!r} for parameter {param_name!r}."
        raise HTTPException(
            422,
            msg,
            error_code="validation_error",
            errors=(FieldError(loc=(location, param_name), message=msg, type="float_parsing"),),
        ) from exc


def coerce_uuid(raw: str, param_name: str, *, location: str = "param") -> UUID:
    """Parse a UUID query or path string strictly."""
    try:
        return UUID(raw)
    except ValueError as exc:
        msg = f"Invalid UUID value {raw!r} for parameter {param_name!r}."
        raise HTTPException(
            422,
            msg,
            error_code="validation_error",
            errors=(FieldError(loc=(location, param_name), message=msg, type="uuid_parsing"),),
        ) from exc


def render_manifest_json(
    registry: RouteRegistry,
    *,
    di_graph: DependencyGraph | None = None,
    templates: Sequence[str] = (),
    react_pages: Sequence[str] = (),
    file_routes: Sequence[dict[str, object]] = (),
    images: ImageManifest | None = None,
    ssg_pages: Sequence[SSGPageRecord] = (),
    startup_hooks: Sequence[LifecycleHook] = (),
    shutdown_hooks: Sequence[LifecycleHook] = (),
) -> str:
    """Render deterministic static route and DI manifest JSON using relative paths only."""
    routes = registry.freeze()
    providers_payload: list[dict[str, object]] = []
    if di_graph is not None:
        for spec in sorted(di_graph.providers.values(), key=lambda s: token_label(s.token)):
            providers_payload.append(
                {
                    "token": token_label(spec.token),
                    "scope": str(spec.scope),
                    "kind": spec.kind,
                    "provider": f"{spec.target_module}:{spec.target_qualname}",
                    "dependencies": [token_label(dep.token) for dep in spec.dependencies],
                }
            )

    payload: dict[str, object] = {
        "schema_version": 2,
        "route_count": len(routes),
        "provider_count": len(providers_payload),
        "routes": [
            {
                "method": route_def.method,
                "path": route_def.normalized_path,
                "name": route_def.name,
                "status_code": route_def.status_code,
                "async": route_def.is_async,
                "tags": list(route_def.tags),
                "handler": f"{route_def.handler_module}:{route_def.handler_qualname}",
                "path_params": [p.name for p in route_def.path_params],
                "query_params": [q.alias or q.name for q in route_def.query_params],
                "di_params": [token_label(d.annotation) for d in route_def.di_params],
                "has_body": route_def.body_param is not None,
                "has_multipart": bool(route_def.file_params),
                "file_params": [f.alias or f.name for f in route_def.file_params],
                "render_mode": route_def.render_mode or "json",
                "version": route_def.version,
                "include_in_schema": route_def.include_in_schema,
                "responses": [r.status_code for r in route_def.responses],
                "auth": (
                    {
                        "scopes": list(route_def.auth.scopes),
                        "www_authenticate": route_def.auth.www_authenticate,
                    }
                    if route_def.auth is not None
                    else None
                ),
                "is_public": route_def.is_public,
                "middleware_count": len(route_def.middlewares),
                "cache_control": (
                    route_def.cache_control.header_value
                    if route_def.cache_control is not None
                    else None
                ),
                "response_headers": {
                    k.decode("ascii"): v.decode("latin-1") for k, v in route_def.response_headers
                },
                "server_cache": (
                    {
                        "ttl": route_def.server_cache.ttl,
                        "namespace": route_def.server_cache.namespace,
                        "vary": list(route_def.server_cache.vary),
                    }
                    if route_def.server_cache is not None
                    else None
                ),
                "rate_limits": [
                    {
                        "requests": rl.requests,
                        "window_seconds": rl.window_seconds,
                        "key": rl.key if isinstance(rl.key, str) else "callable",
                        "scope_name": rl.scope_name,
                    }
                    for rl in route_def.rate_limits
                ],
                "csrf": route_def.csrf_required,
                "transactional": route_def.transactional,
                "source_file": route_def.source_file,
            }
            for route_def in routes
        ],
        "providers": providers_payload,
    }
    if templates:
        payload["templates"] = list(templates)
    if react_pages:
        payload["react_pages"] = list(react_pages)
    if file_routes:
        payload["file_routes"] = list(file_routes)
    if images is not None and images.entries:
        payload["images"] = images.to_dict()
    if ssg_pages:
        payload["ssg_pages"] = [
            {
                "url_path": rec.url_path,
                "file_path": rec.file_path,
                "source_route": rec.source_route,
                "sha256": rec.sha256,
                "revalidate": rec.revalidate,
            }
            for rec in ssg_pages
        ]
    sorted_startup = sort_lifecycle_hooks(startup_hooks, phase="startup")
    sorted_shutdown = sort_lifecycle_hooks(shutdown_hooks, phase="shutdown")
    if sorted_startup:
        payload["startup_hooks"] = [f"{h.__module__}:{h.__qualname__}" for h in sorted_startup]
    if sorted_shutdown:
        payload["shutdown_hooks"] = [f"{h.__module__}:{h.__qualname__}" for h in sorted_shutdown]
    return json.dumps(payload, indent=2) + "\n"


def build_compiled_artifacts(
    registry: RouteRegistry,
    *,
    output_dir: Path,
    di_graph: DependencyGraph | None = None,
    max_body_bytes: int = 1_048_576,
    app_settings: AppBuildSettings | None = None,
    templates_config: TemplateConfig | None = None,
    compile_templates_aot: bool = True,
    react_config: ReactConfig | None = None,
    build_frontend: bool = True,
    frontend_bundler: FrontendBundler | None = None,
    images_config: ImageConfig | None = None,
    build_ssg: bool = True,
    startup_hooks: Sequence[LifecycleHook] = (),
    shutdown_hooks: Sequence[LifecycleHook] = (),
) -> BuildArtifactResult:
    """Write compiled_app.py, manifest.json, types.ts, and openapi.json into *output_dir*."""
    routes = registry.freeze()
    output_dir.mkdir(parents=True, exist_ok=True)
    compiled_app_path = output_dir / "compiled_app.py"
    manifest_path = output_dir / "manifest.json"
    types_path = output_dir / "types.ts"
    openapi_path = output_dir / "openapi.json"

    default_mode = (
        app_settings.rendering.default_mode
        if app_settings is not None and app_settings.rendering is not None
        else None
    )
    has_templates = (
        any((r.render_mode or default_mode) == "template" for r in routes)
        or templates_config is not None
        or (app_settings is not None and app_settings.templates is not None)
        or bool(extract_static_template_references(routes))
    )
    resolved_tpl: TemplateConfig | None = None
    discovered_templates: tuple[str, ...] = ()
    compiled_tpl_dir_str: str | None = None
    if has_templates:
        resolved_tpl = (
            templates_config
            or (app_settings.templates if app_settings is not None else None)
            or load_pyproject_templates_config()
            or TemplateConfig()
        )
        discovered_templates = validate_template_references(routes, resolved_tpl)
        if compile_templates_aot:
            compiled_tpl_path = output_dir / "templates"
            discovered_templates = precompile_templates(resolved_tpl, compiled_tpl_path)
            compiled_tpl_dir_str = compiled_tpl_path.as_posix()

    resolved_images = (
        images_config
        or (app_settings.images if app_settings is not None else None)
        or load_pyproject_images_config()
    )
    image_manifest: ImageManifest | None = None
    image_manifest_path_str: str | None = None
    if resolved_images is not None:
        image_manifest = build_image_manifest(resolved_images, output_dir)
        image_manifest_path_str = (
            (output_dir / "image-manifest.json").as_posix()
            if not output_dir.is_absolute()
            else None
        )

    pyproject_react = load_pyproject_react_config()
    has_react = (
        any((r.render_mode or default_mode) == "react" for r in routes)
        or react_config is not None
        or (app_settings is not None and app_settings.react is not None)
        or (pyproject_react is not None and pyproject_react.file_routing)
        or bool(extract_static_react_references(routes))
    )
    resolved_react: ReactConfig | None = None
    discovered_react_pages: tuple[str, ...] = ()
    file_routes_payload: tuple[dict[str, object], ...] = ()
    if has_react:
        base_react = (
            react_config
            or (app_settings.react if app_settings is not None else None)
            or pyproject_react
            or ReactConfig()
        )
        assets_dir_str = (
            (output_dir / "assets").as_posix()
            if base_react.assets_dir == ".shetab/assets"
            else base_react.assets_dir
        )
        ssr_dir_str = (
            (output_dir / "ssr").as_posix()
            if base_react.ssr_dir == ".shetab/ssr"
            else base_react.ssr_dir
        )
        resolved_react = ReactConfig(
            frontend_dir=base_react.frontend_dir,
            pages_dir=base_react.pages_dir,
            assets_url_prefix=base_react.assets_url_prefix,
            assets_dir=assets_dir_str,
            ssr_dir=ssr_dir_str,
            ssr_workers=base_react.ssr_workers,
            ssr_timeout_seconds=base_react.ssr_timeout_seconds,
            node_executable=base_react.node_executable,
            title=base_react.title,
            file_routing=base_react.file_routing,
            router=base_react.router,
            route_prefix=base_react.route_prefix,
        )
        file_routes_payload = ()
        if resolved_react.file_routing:
            file_manifest: FileRoutingManifest = discover_file_routes(
                resolved_react.pages_dir,
                route_prefix=resolved_react.route_prefix,
            )
            file_routes_payload = tuple(
                {
                    "path": fr.shetab_path,
                    "react_router_path": fr.react_router_path,
                    "component": fr.component,
                    "layouts": list(fr.layouts),
                }
                for fr in file_manifest.routes
            )
            if not any(get_file_route_marker(r.handler) is not None for r in routes):
                unshadowed = filter_unshadowed_file_routes(file_manifest, routes)
                if unshadowed:
                    if registry.is_frozen:
                        expanded = RouteRegistry()
                        for existing_route in routes:
                            expanded.register(existing_route)
                        registry = expanded
                    _populate_registry(
                        registry,
                        functions=build_file_route_handlers(unshadowed),
                    )
                    routes = registry.freeze()
        pages_map = validate_react_references(routes, resolved_react)
        discovered_react_pages = tuple(sorted(pages_map.keys()))
        if build_frontend and pages_map:
            bundler = frontend_bundler if frontend_bundler is not None else ViteBundler()
            if isinstance(bundler, ViteBundler):
                bundler.build(
                    resolved_react,
                    output_dir=output_dir,
                    pages=pages_map,
                    images_config=resolved_images,
                    image_manifest=image_manifest,
                )
            else:
                bundler.build(resolved_react, output_dir=output_dir, pages=pages_map)

    ssg_records: tuple[SSGPageRecord, ...] = ()
    if build_ssg and any((r.render_mode or default_mode) == "ssg" for r in routes):
        ssg_records = generate_static_pages(
            routes,
            output_dir=output_dir,
            di_graph=di_graph,
            templates_config=resolved_tpl,
            compiled_templates_dir=compiled_tpl_dir_str,
            react_config=resolved_react,
            default_mode=default_mode,
        )

    compiled_source = render_compiled_app_source(
        registry,
        di_graph=di_graph,
        max_body_bytes=max_body_bytes,
        app_settings=app_settings,
        templates_config=resolved_tpl,
        compiled_templates_dir=compiled_tpl_dir_str,
        react_config=resolved_react,
        images_config=resolved_images,
        image_manifest_path=image_manifest_path_str,
        ssg_pages=ssg_records,
        startup_hooks=startup_hooks,
        shutdown_hooks=shutdown_hooks,
    )
    manifest_source = render_manifest_json(
        registry,
        di_graph=di_graph,
        templates=discovered_templates,
        react_pages=discovered_react_pages,
        file_routes=file_routes_payload,
        images=image_manifest,
        ssg_pages=ssg_records,
        startup_hooks=startup_hooks,
        shutdown_hooks=shutdown_hooks,
    )
    types_source = render_typescript_definitions(registry)
    effective_require_auth = (
        app_settings.require_auth_by_default if app_settings is not None else False
    )
    openapi_source = render_openapi_json(
        registry,
        require_auth_by_default=effective_require_auth,
    )

    compiled_app_path.write_text(compiled_source, encoding="utf-8")
    manifest_path.write_text(manifest_source, encoding="utf-8")
    types_path.write_text(types_source, encoding="utf-8")
    openapi_path.write_text(openapi_source, encoding="utf-8")

    return BuildArtifactResult(
        compiled_app_path=compiled_app_path,
        manifest_path=manifest_path,
        types_path=types_path,
        openapi_path=openapi_path,
        route_count=len(routes),
        ssg_count=len(ssg_records),
    )
