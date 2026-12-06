"""ShetabPy ASGI application entrypoint, middleware pipeline, DI, and exception dispatch."""

from __future__ import annotations

import asyncio
import inspect
import itertools
import logging
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from pathlib import Path
from types import TracebackType
from typing import cast, overload
from uuid import uuid4

from pydantic_core import to_json

from shetabpy.cache import CacheBackend, CacheConfig, create_cache_backend
from shetabpy.config import ShetabConfig
from shetabpy.core.asgi import (
    ASGIHeader,
    HTTPHandler,
    HTTPScope,
    LifespanScope,
    Receive,
    Scope,
    Send,
    encode_headers,
    extract_header,
    send_html_bytes,
    send_json_bytes,
)
from shetabpy.core.compiler import (
    CompiledApplication,
    build_application_bundle,
    compile_registry,
)
from shetabpy.core.context import (
    AppState,
    RequestContext,
    get_active_render_mode,
    get_request_context,
    reset_active_render_mode,
    reset_request_context,
    set_active_render_mode,
    set_request_context,
)
from shetabpy.core.discovery import discover_caller_module
from shetabpy.core.lifecycle import (
    LifecycleHook,
    LifecycleManager,
    sort_lifecycle_hooks,
    validate_lifecycle_hook_signature,
)
from shetabpy.core.metadata import HTML_RENDER_MODES, RouteDefinition
from shetabpy.di.container import DIContainer, OverrideHandle
from shetabpy.exceptions import (
    ClientDisconnect,
    ConfigurationError,
    HTTPException,
    LifecycleError,
    serialize_error,
)
from shetabpy.http.csrf import CSRFConfig, csrf_cookie_middleware
from shetabpy.http.middleware import Middleware, build_middleware_chain
from shetabpy.http.rate_limit import (
    RateLimitBackend,
    RateLimitConfig,
    create_rate_limit_backend,
)
from shetabpy.http.request import Request
from shetabpy.http.response import Response
from shetabpy.http.security import (
    CORSConfig,
    SecurityHeadersConfig,
    body_size_limit_middleware,
    cors_middleware,
    security_headers_middleware,
)
from shetabpy.logging import configure_logging
from shetabpy.rendering.html import SafeHTML, render_html_error_page
from shetabpy.rendering.images.types import ImageConfig, ImageManifest
from shetabpy.rendering.react.bundler import extract_static_react_references
from shetabpy.rendering.react.renderer import ReactRenderer
from shetabpy.rendering.react.runtime import NodeSSRPool
from shetabpy.rendering.react.ssg import DynamicSSGEngine
from shetabpy.rendering.react.types import ReactConfig
from shetabpy.rendering.registry import RenderRegistry
from shetabpy.rendering.static import StaticMount
from shetabpy.rendering.templates.engine import JinjaTemplateEngine, TemplateConfig
from shetabpy.rendering.types import RenderingConfig
from shetabpy.routing.registry import RouteRegistry
from shetabpy.routing.router import Router
from shetabpy.storage import StorageBackend, StorageConfig, create_storage_backend

ASGIExceptionHandler = Callable[[HTTPScope, Exception, Send], Awaitable[None]]
RequestExceptionHandler = Callable[[Request, Exception], Awaitable[object] | object]
ExceptionHandler = ASGIExceptionHandler | RequestExceptionHandler
_InternalExceptionHandler = Callable[[HTTPScope, Receive, Exception, Send], Awaitable[None]]


def _flatten_exception_group(group: BaseExceptionGroup[BaseException]) -> list[BaseException]:
    leaves: list[BaseException] = []
    for item in group.exceptions:
        if isinstance(item, BaseExceptionGroup):
            leaves.extend(_flatten_exception_group(cast("BaseExceptionGroup[BaseException]", item)))
        else:
            leaves.append(item)
    return leaves


class _ResponseState:
    __slots__ = ("error_logged", "started")

    def __init__(self) -> None:
        self.started: bool = False
        self.error_logged: bool = False


_current_response_state: ContextVar[_ResponseState | None] = ContextVar(
    "shetab_response_state",
    default=None,
)


def _prefers_html_error(accept_header: str | None, *, default_html: bool) -> bool:
    """Negotiate HTML vs JSON error formatting from the HTTP Accept header."""
    if not accept_header or not accept_header.strip():
        return default_html

    q_html: float | None = None
    q_json: float | None = None

    for part in accept_header.split(","):
        segments = [seg.strip() for seg in part.split(";")]
        media = segments[0].lower()
        if not media:
            continue
        q = 1.0
        for param in segments[1:]:
            if param.lower().startswith("q="):
                try:
                    parsed_q = float(param[2:].strip())
                except ValueError:
                    parsed_q = 1.0
                q = max(0.0, min(1.0, parsed_q))
                break

        if media in {"text/html", "application/xhtml+xml"}:
            q_html = q if q_html is None else max(q_html, q)
        elif media in {"application/json", "application/problem+json"} or (
            media.startswith("application/") and media.endswith("+json")
        ):
            q_json = q if q_json is None else max(q_json, q)

    if q_html is None and q_json is None:
        return default_html
    if q_html is not None and q_json is None:
        return q_html > 0.0
    if q_json is not None and q_html is None:
        return q_json == 0.0
    assert q_html is not None and q_json is not None
    if q_html > q_json:
        return True
    if q_json > q_html:
        return False
    return default_html


class Shetab:
    """Core ASGI 3.0 application container with isolated per-instance state, DI, and middleware."""

    _shetab_app_marker: bool = True

    def __init__(
        self,
        *,
        config: ShetabConfig | None = None,
        debug: bool | None = None,
        http_handler: HTTPHandler | None = None,
        scan: Sequence[str] | None = None,
        routes: Sequence[Callable[..., object]] | None = None,
        routers: Sequence[Router] | None = None,
        controllers: Sequence[type[object]] | None = None,
        services: Sequence[type[object]] | None = None,
        providers: Sequence[Callable[..., object]] | None = None,
        container: DIContainer | None = None,
        middlewares: Sequence[Middleware] | None = None,
        cors: CORSConfig | None = None,
        security_headers: SecurityHeadersConfig | None = None,
        rendering: RenderingConfig | None = None,
        render_registry: RenderRegistry | None = None,
        static_mounts: Sequence[StaticMount] | None = None,
        templates: TemplateConfig | None = None,
        react: ReactConfig | None = None,
        images: ImageConfig | None = None,
        cache: CacheConfig | None = None,
        cache_backend: CacheBackend | None = None,
        rate_limit: RateLimitConfig | None = None,
        rate_limit_backend: RateLimitBackend | None = None,
        storage: StorageConfig | None = None,
        storage_backend: StorageBackend | None = None,
        csrf: CSRFConfig | None = None,
        require_auth_by_default: bool | None = None,
        startup_hooks: Sequence[LifecycleHook] | None = None,
        shutdown_hooks: Sequence[LifecycleHook] | None = None,
        auto_discover: bool = True,
    ) -> None:
        base_cfg = ShetabConfig() if config is None else config
        updates: dict[str, bool] = {}
        if debug is not None:
            updates["debug"] = debug
        if require_auth_by_default is not None:
            updates["require_auth_by_default"] = require_auth_by_default
        resolved_config = base_cfg.model_copy(update=updates) if updates else base_cfg

        self.config: ShetabConfig = resolved_config
        self.logger: logging.Logger = configure_logging(
            self.config,
            logger_name=f"shetabpy.app.{id(self)}",
        )
        self.lifecycle: LifecycleManager = LifecycleManager()
        self.state: AppState = AppState()
        self._exception_handlers: dict[type[Exception], _InternalExceptionHandler] = {}
        self._status_handlers: dict[int, _InternalExceptionHandler] = {}
        self._explicit_http_handler: bool = http_handler is not None
        self._functions: list[Callable[..., object]] = list(routes or ())
        self._controllers: list[type[object]] = list(controllers or ())
        self._routers: list[Router] = list(routers or ())
        self._services: list[type[object]] = list(services or ())
        self._providers: list[Callable[..., object]] = list(providers or ())
        self._startup_hooks: list[LifecycleHook] = list(startup_hooks or ())
        self._shutdown_hooks: list[LifecycleHook] = list(shutdown_hooks or ())
        for hook in (*self._startup_hooks, *self._shutdown_hooks):
            validate_lifecycle_hook_signature(hook)
        self._registered_startup_hook_ids: set[int] = set()
        self._registered_shutdown_hook_ids: set[int] = set()
        self._scan_modules: tuple[str, ...] = tuple(scan or ())
        self._middlewares: list[Middleware] = list(middlewares or ())
        self._cors_config: CORSConfig | None = cors
        self._security_headers_config: SecurityHeadersConfig | None = security_headers
        if (
            rendering is not None
            and render_registry is not None
            and rendering != render_registry.config
        ):
            raise ConfigurationError(
                "Cannot pass conflicting `rendering` and `render_registry` configurations."
            )
        self._render_registry: RenderRegistry = (
            render_registry if render_registry is not None else RenderRegistry(config=rendering)
        )
        self._static_mounts: list[StaticMount] = list(static_mounts or ())
        self._templates_config: TemplateConfig | None = templates
        self._react_config: ReactConfig | None = react
        self._images_config: ImageConfig | None = images
        self._cache_config: CacheConfig = cache if cache is not None else CacheConfig()
        self._cache_backend: CacheBackend = (
            cache_backend if cache_backend is not None else create_cache_backend(self._cache_config)
        )
        self._rate_limit_config: RateLimitConfig = (
            rate_limit if rate_limit is not None else RateLimitConfig()
        )
        self._rate_limit_backend: RateLimitBackend = (
            rate_limit_backend
            if rate_limit_backend is not None
            else create_rate_limit_backend(
                self._rate_limit_config,
                cache_backend=self._cache_backend,
            )
        )
        self._storage_config: StorageConfig = storage if storage is not None else StorageConfig()
        self._storage_backend: StorageBackend = (
            storage_backend
            if storage_backend is not None
            else create_storage_backend(self._storage_config)
        )
        self._csrf_config: CSRFConfig | None = csrf
        self._react_pool: NodeSSRPool | None = None
        self._react_lifecycle_attached: bool = False
        self._compiled: CompiledApplication | None = None
        self._req_id_prefix: str = uuid4().hex[:16]
        self._req_counter: itertools.count[int] = itertools.count(1)
        self.container: DIContainer = container if container is not None else DIContainer()
        if self.container.graph.get(ShetabConfig) is None:
            self.container.graph.add_instance(ShetabConfig, self.config, replace=True)
        if self.container.graph.get(CacheConfig) is None:
            self.container.graph.add_instance(CacheConfig, self._cache_config, replace=True)
        if self.container.graph.get(CacheBackend) is None:
            self.container.graph.add_instance(CacheBackend, self._cache_backend, replace=True)
        if self.container.graph.get(RateLimitConfig) is None:
            self.container.graph.add_instance(
                RateLimitConfig, self._rate_limit_config, replace=True
            )
        if self.container.graph.get(RateLimitBackend) is None:
            self.container.graph.add_instance(
                RateLimitBackend, self._rate_limit_backend, replace=True
            )
        if self.container.graph.get(StorageConfig) is None:
            self.container.graph.add_instance(StorageConfig, self._storage_config, replace=True)
        if self.container.graph.get(StorageBackend) is None:
            self.container.graph.add_instance(StorageBackend, self._storage_backend, replace=True)

        async def _cache_startup() -> None:
            await self._cache_backend.startup()

        async def _rl_startup() -> None:
            await self._rate_limit_backend.startup()

        async def _storage_startup() -> None:
            await self._storage_backend.startup()

        async def _storage_shutdown() -> None:
            await self._storage_backend.shutdown()

        async def _rl_shutdown() -> None:
            await self._rate_limit_backend.shutdown()

        async def _cache_shutdown() -> None:
            await self._cache_backend.shutdown()

        async def _di_startup() -> None:
            await self.container.startup()

        async def _di_shutdown() -> None:
            await self.container.shutdown()

        self.lifecycle.on_startup(_cache_startup)
        self.lifecycle.on_startup(_rl_startup)
        self.lifecycle.on_startup(_storage_startup)
        self.lifecycle.on_startup(_di_startup)
        self.lifecycle.on_shutdown(_di_shutdown)
        self.lifecycle.on_shutdown(_storage_shutdown)
        self.lifecycle.on_shutdown(_rl_shutdown)
        self.lifecycle.on_shutdown(_cache_shutdown)

        if http_handler is not None:
            self._http_handler: HTTPHandler = http_handler
            self._sync_user_lifecycle_hooks()
        else:
            has_explicit_route_inputs = bool(
                self._scan_modules
                or self._functions
                or self._controllers
                or self._routers
                or self._startup_hooks
                or self._shutdown_hooks
            )
            if not has_explicit_route_inputs and auto_discover:
                discovered = discover_caller_module()
                self._functions.extend(discovered.functions)
                self._controllers.extend(discovered.controllers)
                self._routers.extend(discovered.routers)
                for svc in discovered.services:
                    if svc not in self._services:
                        self._services.append(svc)
                for prov in discovered.providers:
                    if prov not in self._providers:
                        self._providers.append(prov)
                for s_hook in discovered.startup_hooks:
                    if s_hook not in self._startup_hooks:
                        self._startup_hooks.append(s_hook)
                for sd_hook in discovered.shutdown_hooks:
                    if sd_hook not in self._shutdown_hooks:
                        self._shutdown_hooks.append(sd_hook)
            self._recompile_routes()

        self._pipeline: HTTPHandler = self._build_pipeline()

    def _sync_user_lifecycle_hooks(self) -> None:
        for hook in sort_lifecycle_hooks(self._startup_hooks, phase="startup"):
            if id(hook) not in self._registered_startup_hook_ids:
                self._registered_startup_hook_ids.add(id(hook))
                self.lifecycle.on_startup(hook)
        for hook in reversed(sort_lifecycle_hooks(self._shutdown_hooks, phase="shutdown")):
            if id(hook) not in self._registered_shutdown_hook_ids:
                self._registered_shutdown_hook_ids.add(id(hook))
                self.lifecycle.on_shutdown(hook)

    def _build_pipeline(self) -> HTTPHandler:
        inner_chain: list[Middleware] = [
            body_size_limit_middleware(self.config.max_request_body_bytes),
            *self._middlewares,
        ]
        if self._csrf_config is not None:
            inner_chain.append(csrf_cookie_middleware(self._csrf_config))
        wrapped_handler = build_middleware_chain(self._http_handler, inner_chain)
        if self._cors_config is None and self._security_headers_config is None:
            return wrapped_handler

        def _wrap_error_boundary(target: HTTPHandler) -> HTTPHandler:
            async def _error_boundary(scope: HTTPScope, receive: Receive, send: Send) -> None:
                try:
                    await target(scope, receive, send)
                except Exception as exc:
                    ctx = get_request_context()
                    request_id = (
                        ctx.request_id
                        if ctx is not None
                        else (extract_header(scope, b"x-request-id") or "-")
                    )
                    await self._handle_exception(scope, receive, exc, send, request_id)

            return _error_boundary

        current = wrapped_handler
        if self._cors_config is not None:
            current = cors_middleware(self._cors_config)(_wrap_error_boundary(current))
        if self._security_headers_config is not None:
            current = security_headers_middleware(self._security_headers_config)(
                _wrap_error_boundary(current)
            )
        return current

    def _recompile_routes(self) -> None:
        bundle = build_application_bundle(
            scan=self._scan_modules,
            functions=self._functions,
            controllers=self._controllers,
            routers=self._routers,
            services=self._services,
            providers=self._providers,
            config=self.config,
            react_config=self._react_config,
            cache_config=self._cache_config,
            cache_backend=self._cache_backend,
            rate_limit_config=self._rate_limit_config,
            rate_limit_backend=self._rate_limit_backend,
            storage_config=self._storage_config,
            storage_backend=self._storage_backend,
        )
        registry = bundle.registry
        di_graph = bundle.di_graph
        for s_hook in bundle.startup_hooks:
            if s_hook not in self._startup_hooks:
                self._startup_hooks.append(s_hook)
        for sd_hook in bundle.shutdown_hooks:
            if sd_hook not in self._shutdown_hooks:
                self._shutdown_hooks.append(sd_hook)
        self._sync_user_lifecycle_hooks()
        self.container.graph = di_graph
        needs_template_engine = (
            self._templates_config is not None
            or self._render_registry.default_mode == "template"
            or any(r.render_mode == "template" for r in registry.routes)
        )
        if needs_template_engine and not self._render_registry.has("template"):
            tpl_cfg = (
                self._templates_config
                if self._templates_config is not None
                else TemplateConfig(auto_reload=not self.config.is_production)
            )
            img_manifest = None
            manifest_file = Path(".shetab/image-manifest.json")
            if self._images_config is not None and manifest_file.is_file():
                img_manifest = ImageManifest.from_file(manifest_file)
            self._render_registry.register(
                "template",
                JinjaTemplateEngine(
                    tpl_cfg,
                    images_config=self._images_config,
                    image_manifest=img_manifest,
                ),
            )
        needs_react_engine = (
            self._react_config is not None
            or self._render_registry.default_mode == "react"
            or any(r.render_mode == "react" for r in registry.routes)
            or bool(extract_static_react_references(registry.routes))
        )
        if needs_react_engine and not self._render_registry.has("react"):
            react_cfg = self._react_config if self._react_config is not None else ReactConfig()
            pool = NodeSSRPool(react_cfg)
            self._react_pool = pool
            self._render_registry.register("react", ReactRenderer(react_cfg, pool=pool))
            if not self._react_lifecycle_attached:
                self.lifecycle.on_startup(pool.startup)
                self.lifecycle.on_shutdown(pool.shutdown)
                self._react_lifecycle_attached = True
            if Path(react_cfg.assets_dir).is_dir() and not any(
                m.url_prefix == react_cfg.assets_url_prefix for m in self._static_mounts
            ):
                self._static_mounts.append(
                    StaticMount(
                        url_prefix=react_cfg.assets_url_prefix,
                        directory=react_cfg.assets_dir,
                        immutable=True,
                    )
                )
        needs_ssg_engine = self._render_registry.default_mode == "ssg" or any(
            r.render_mode == "ssg" for r in registry.routes
        )
        if needs_ssg_engine and not self._render_registry.has("ssg"):
            self._render_registry.register(
                "ssg",
                DynamicSSGEngine(
                    render_registry=self._render_registry,
                    templates_config=self._templates_config,
                ),
            )
        compiled = compile_registry(
            registry,
            container=self.container,
            max_body_bytes=self.config.max_request_body_bytes,
            render_registry=self._render_registry,
            static_mounts=self._static_mounts,
            images_config=self._images_config,
            require_auth_by_default=self.config.require_auth_by_default,
            cache_config=self._cache_config,
            cache_backend=self._cache_backend,
            rate_limit_config=self._rate_limit_config,
            rate_limit_backend=self._rate_limit_backend,
            csrf_config=self._csrf_config,
        )
        self._compiled = compiled
        self._http_handler = compiled.http_handler

    @property
    def cache_config(self) -> CacheConfig:
        """Return the CacheConfig configured on this application."""
        return self._cache_config

    @property
    def cache_backend(self) -> CacheBackend:
        """Return the CacheBackend instance configured on this application."""
        return self._cache_backend

    @property
    def rate_limit_config(self) -> RateLimitConfig:
        """Return the RateLimitConfig configured on this application."""
        return self._rate_limit_config

    @property
    def rate_limit_backend(self) -> RateLimitBackend:
        """Return the RateLimitBackend instance configured on this application."""
        return self._rate_limit_backend

    @property
    def storage_config(self) -> StorageConfig:
        """Return the StorageConfig configured on this application."""
        return self._storage_config

    @property
    def storage_backend(self) -> StorageBackend:
        """Return the StorageBackend instance configured on this application."""
        return self._storage_backend

    @property
    def csrf_config(self) -> CSRFConfig | None:
        """Return the CSRFConfig configured on this application, if any."""
        return self._csrf_config

    @property
    def registry(self) -> RouteRegistry | None:
        """Return the compiled RouteRegistry if route compilation is active."""
        return self._compiled.registry if self._compiled is not None else None

    @property
    def routes(self) -> tuple[RouteDefinition, ...]:
        """Return the compiled, deterministically sorted route definitions."""
        if self._compiled is None:
            return ()
        return self._compiled.registry.routes

    @property
    def cors_config(self) -> CORSConfig | None:
        """Return configured CORSConfig if enabled on this application."""
        return self._cors_config

    @property
    def security_headers_config(self) -> SecurityHeadersConfig | None:
        """Return configured SecurityHeadersConfig if enabled on this application."""
        return self._security_headers_config

    @property
    def middlewares(self) -> tuple[Middleware, ...]:
        """Return registered custom ASGI middlewares."""
        return tuple(self._middlewares)

    @property
    def rendering_config(self) -> RenderingConfig:
        """Return the instance-scoped RenderingConfig for this application."""
        return self._render_registry.config

    @property
    def render_registry(self) -> RenderRegistry:
        """Return the instance-scoped RenderRegistry for this application."""
        return self._render_registry

    @property
    def static_mounts(self) -> tuple[StaticMount, ...]:
        """Return static directory mounts configured on this application."""
        return tuple(self._static_mounts)

    @property
    def templates_config(self) -> TemplateConfig | None:
        """Return TemplateConfig configured on this application, if any."""
        return self._templates_config

    @property
    def react_config(self) -> ReactConfig | None:
        """Return ReactConfig configured on this application, if any."""
        return self._react_config

    @property
    def images_config(self) -> ImageConfig | None:
        """Return ImageConfig configured on this application, if any."""
        return self._images_config

    def mount_static(
        self,
        url_prefix: str,
        directory: str,
        *,
        html: bool = False,
        cache_control: str = "public, max-age=3600",
        immutable: bool = False,
    ) -> StaticMount:
        """Mount a static directory under *url_prefix* before application startup."""
        if self._explicit_http_handler:
            raise ConfigurationError(
                "Cannot call mount_static() when a custom http_handler was explicitly provided."
            )
        if self.lifecycle.state == "running":
            raise LifecycleError("Cannot add static mounts while the application is running.")
        mount = StaticMount(
            url_prefix=url_prefix,
            directory=directory,
            html=html,
            cache_control=cache_control,
            immutable=immutable,
        )
        self._static_mounts.append(mount)
        self._recompile_routes()
        self._pipeline = self._build_pipeline()
        return mount

    def add_middleware(self, middleware: Middleware) -> Middleware:
        """Register an ASGI middleware and rebuild the precomputed pipeline before startup."""
        if self.lifecycle.state == "running":
            raise LifecycleError("Cannot add middleware while the application is running.")
        self._middlewares.append(middleware)
        self._pipeline = self._build_pipeline()
        return middleware

    def override(self, token: object, replacement: object) -> OverrideHandle:
        """Override a DI token on this application instance (for isolated testing)."""
        return self.container.override(token, replacement)

    def clear_overrides(self) -> None:
        """Clear all DI overrides registered on this application instance."""
        self.container.clear_overrides()

    def add_service(self, service_cls: type[object]) -> type[object]:
        """Register an additional @Service class before startup."""
        if self._explicit_http_handler:
            raise ConfigurationError(
                "Cannot call add_service() when a custom http_handler was explicitly provided."
            )
        if self.lifecycle.state == "running":
            raise LifecycleError("Cannot modify DI services while the application is running.")
        self._services.append(service_cls)
        self._recompile_routes()
        self._pipeline = self._build_pipeline()
        return service_cls

    def add_provider(self, provider_fn: Callable[..., object]) -> Callable[..., object]:
        """Register an additional @Provider factory before startup."""
        if self._explicit_http_handler:
            raise ConfigurationError(
                "Cannot call add_provider() when a custom http_handler was explicitly provided."
            )
        if self.lifecycle.state == "running":
            raise LifecycleError("Cannot modify DI providers while the application is running.")
        self._providers.append(provider_fn)
        self._recompile_routes()
        self._pipeline = self._build_pipeline()
        return provider_fn

    def add_route(self, handler: Callable[..., object]) -> Callable[..., object]:
        """Register an additional decorated route handler before startup."""
        if self._explicit_http_handler:
            raise ConfigurationError(
                "Cannot call add_route() when a custom http_handler was explicitly provided."
            )
        if self.lifecycle.state == "running":
            raise LifecycleError("Cannot modify routes while the application is running.")
        self._functions.append(handler)
        self._recompile_routes()
        self._pipeline = self._build_pipeline()
        return handler

    def include_router(self, router: Router) -> None:
        """Mount a Router onto this application before startup."""
        if self._explicit_http_handler:
            raise ConfigurationError(
                "Cannot call include_router() when a custom http_handler was explicitly provided."
            )
        if self.lifecycle.state == "running":
            raise LifecycleError("Cannot modify routes while the application is running.")
        self._routers.append(router)
        self._recompile_routes()
        self._pipeline = self._build_pipeline()

    def on_startup(self, hook: LifecycleHook) -> LifecycleHook:
        """Register an application startup hook (executed in FIFO order)."""
        return self.lifecycle.on_startup(hook)

    def on_shutdown(self, hook: LifecycleHook) -> LifecycleHook:
        """Register an application shutdown hook (executed in LIFO order)."""
        return self.lifecycle.on_shutdown(hook)

    def set_http_handler(self, handler: HTTPHandler) -> HTTPHandler:
        """Assign the primary HTTP ASGI handler for this application."""
        self._explicit_http_handler = True
        self._compiled = None
        self._http_handler = handler
        self._pipeline = self._build_pipeline()
        return handler

    def _adapt_exception_handler(
        self,
        handler: Callable[..., object],
        *,
        expected_exc_type: type[Exception] | None = None,
    ) -> _InternalExceptionHandler:
        sig = inspect.signature(handler)
        pos_params = [
            p
            for p in sig.parameters.values()
            if p.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            )
        ]
        if len(pos_params) == 3:
            asgi_handler = cast("ASGIExceptionHandler", handler)

            async def _asgi_adapter(
                scope: HTTPScope,
                receive: Receive,
                exc: Exception,
                send: Send,
            ) -> None:
                del receive
                if expected_exc_type is not None and not isinstance(exc, expected_exc_type):
                    raise exc
                await asgi_handler(scope, exc, send)

            return _asgi_adapter

        if len(pos_params) == 2:
            is_async = inspect.iscoroutinefunction(handler)
            req_handler = cast("Callable[[Request, Exception], object]", handler)
            max_body_bytes = self.config.max_request_body_bytes

            async def _request_adapter(
                scope: HTTPScope,
                receive: Receive,
                exc: Exception,
                send: Send,
            ) -> None:
                if expected_exc_type is not None and not isinstance(exc, expected_exc_type):
                    raise exc
                req = Request(scope, receive, max_body_bytes=max_body_bytes)
                if is_async:
                    result = await cast("Awaitable[object]", req_handler(req, exc))
                else:
                    result = await asyncio.to_thread(req_handler, req, exc)
                    if inspect.isawaitable(result):
                        result = await result
                if isinstance(result, Response):
                    await result(scope, receive, send)
                    return
                status = exc.status_code if isinstance(exc, HTTPException) else 500
                if isinstance(result, SafeHTML):
                    await send_html_bytes(send, status, result.value.encode("utf-8"))
                    return
                await send_json_bytes(send, status, to_json(result))

            return _request_adapter

        raise ConfigurationError(
            "Exception handler must accept either (request, exc) or (scope, exc, send)."
        )

    @overload
    def exception_handler[TExc: Exception](
        self,
        exc_or_status: type[TExc],
    ) -> Callable[
        [
            Callable[[HTTPScope, TExc, Send], Awaitable[None]]
            | Callable[[Request, TExc], Awaitable[object] | object]
        ],
        Callable[..., object],
    ]: ...

    @overload
    def exception_handler(
        self,
        exc_or_status: int,
    ) -> Callable[
        [
            Callable[[HTTPScope, HTTPException, Send], Awaitable[None]]
            | Callable[[HTTPScope, Exception, Send], Awaitable[None]]
            | Callable[[Request, HTTPException], Awaitable[object] | object]
            | Callable[[Request, Exception], Awaitable[object] | object]
        ],
        Callable[..., object],
    ]: ...

    def exception_handler(
        self,
        exc_or_status: type[Exception] | int,
    ) -> Callable[[Callable[..., object]], Callable[..., object]]:
        """Register a typed exception or HTTP status-code handler."""
        if self.lifecycle.state == "running":
            raise LifecycleError(
                "Cannot register exception handlers while the application is running."
            )

        if isinstance(exc_or_status, int) and not isinstance(exc_or_status, bool):
            status_code = exc_or_status
            if not (100 <= status_code <= 599):
                raise ConfigurationError(
                    f"HTTP status code for exception_handler must be 100..599, got {status_code}."
                )

            def status_decorator(handler: Callable[..., object]) -> Callable[..., object]:
                self._status_handlers[status_code] = self._adapt_exception_handler(handler)
                return handler

            return status_decorator

        raw_target = cast("object", exc_or_status)
        if not isinstance(raw_target, type) or not issubclass(raw_target, Exception):
            raise ConfigurationError(
                f"exception_handler expected an Exception subclass or HTTP status code, "
                f"got {exc_or_status!r}."
            )

        exc_type = raw_target

        def type_decorator(handler: Callable[..., object]) -> Callable[..., object]:
            self._exception_handlers[exc_type] = self._adapt_exception_handler(
                handler,
                expected_exc_type=exc_type,
            )
            return handler

        return type_decorator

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
        scope_type = scope.get("type")
        if (
            scope_type == "http"
            and isinstance(scope.get("method"), str)
            and isinstance(scope.get("path"), str)
        ):
            await self._handle_http(cast("HTTPScope", scope), receive, send)
            return

        if scope_type == "lifespan":
            await self.lifecycle.handle_lifespan(cast("LifespanScope", scope), receive, send)
            return

        raise NotImplementedError(
            f"ASGI scope type {scope_type!r} is not supported in the current foundation."
        )

    async def _handle_http(self, scope: HTTPScope, receive: Receive, send: Send) -> None:
        raw_request_id = extract_header(scope, b"x-request-id")
        if (
            raw_request_id is None
            or not raw_request_id.strip()
            or "\r" in raw_request_id
            or "\n" in raw_request_id
            or "\x00" in raw_request_id
        ):
            request_id = f"{self._req_id_prefix}{next(self._req_counter):016x}"
        else:
            request_id = raw_request_id

        request_id_bytes = request_id.encode("latin-1")
        resp_state = _ResponseState()
        is_head = scope["method"] == "HEAD"

        async def tracked_send(message: dict[str, object]) -> None:
            msg_type = message.get("type")
            if msg_type == "http.response.start":
                resp_state.started = True
                raw_headers = list(cast("list[ASGIHeader]", message.get("headers", [])))
                if not any(name.lower() == b"x-request-id" for name, _ in raw_headers):
                    raw_headers.append((b"x-request-id", request_id_bytes))
                    message = {**message, "headers": raw_headers}
                await send(message)
                return
            if is_head and msg_type == "http.response.body":
                if not message.get("more_body", False):
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                return
            await send(message)

        context = RequestContext(
            request_id=request_id,
            method=scope["method"],
            path=scope["path"],
            trusted_proxies=self.config.trusted_proxies,
        )
        token = set_request_context(context)
        render_token = set_active_render_mode(self._render_registry.default_mode)
        resp_token = _current_response_state.set(resp_state)
        try:
            await self._pipeline(scope, receive, tracked_send)
        except Exception as exc:
            await self._handle_exception(scope, receive, exc, tracked_send, request_id)
        finally:
            _current_response_state.reset(resp_token)
            reset_active_render_mode(render_token)
            reset_request_context(token)

    def _unwrap_exception_group(self, exc: Exception) -> Exception:
        if not isinstance(exc, ExceptionGroup):
            return exc
        if ExceptionGroup in self._exception_handlers:
            return cast("Exception", exc)
        raw_group = cast("BaseExceptionGroup[BaseException]", exc)
        leaves = _flatten_exception_group(raw_group)
        if not leaves:
            return cast("Exception", raw_group)
        if all(isinstance(item, ClientDisconnect) for item in leaves):
            return cast("ClientDisconnect", leaves[0])
        if len(leaves) == 1 and isinstance(leaves[0], Exception):
            return leaves[0]
        if all(isinstance(item, HTTPException) for item in leaves):
            http_leaves = cast("list[HTTPException]", leaves)
            return max(http_leaves, key=lambda item: item.status_code)
        return cast("Exception", raw_group)

    def _resolve_exception_handler(
        self,
        exc: Exception,
        *,
        stop_at: type[Exception] | None = None,
    ) -> _InternalExceptionHandler | None:
        for cls in type(exc).__mro__:
            if stop_at is not None and cls is stop_at:
                break
            handler = self._exception_handlers.get(cast("type[Exception]", cls))
            if handler is not None:
                return handler
        return None

    async def _handle_exception(
        self,
        scope: HTTPScope,
        receive: Receive,
        exc: Exception,
        send: Send,
        request_id: str,
    ) -> None:
        resp_state = _current_response_state.get()
        if resp_state is not None and resp_state.started:
            if isinstance(exc, ClientDisconnect):
                if not resp_state.error_logged:
                    resp_state.error_logged = True
                    self.logger.info(
                        "Client disconnected after HTTP response started",
                        extra={
                            "request_id": request_id,
                            "method": scope["method"],
                            "path": scope["path"],
                        },
                    )
                return
            if not resp_state.error_logged:
                resp_state.error_logged = True
                self.logger.exception(
                    "Exception raised after HTTP response started",
                    extra={
                        "request_id": request_id,
                        "method": scope["method"],
                        "path": scope["path"],
                    },
                    exc_info=exc,
                )
            raise exc

        exc = self._unwrap_exception_group(exc)

        custom_handler: _InternalExceptionHandler | None = None
        if isinstance(exc, HTTPException):
            custom_handler = self._resolve_exception_handler(exc, stop_at=HTTPException)
            if custom_handler is None:
                custom_handler = self._status_handlers.get(exc.status_code)
            if custom_handler is None:
                custom_handler = self._resolve_exception_handler(exc)
        else:
            custom_handler = self._resolve_exception_handler(exc)

        if custom_handler is not None:
            try:
                await custom_handler(scope, receive, exc, send)
                return
            except Exception as handler_exc:
                if resp_state is not None and resp_state.started:
                    if not resp_state.error_logged:
                        resp_state.error_logged = True
                        self.logger.exception(
                            "Custom exception handler failed after response started",
                            extra={
                                "request_id": request_id,
                                "method": scope["method"],
                                "path": scope["path"],
                            },
                            exc_info=handler_exc,
                        )
                    raise handler_exc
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

        if isinstance(exc, ClientDisconnect):
            self.logger.info(
                "Client disconnected during HTTP request",
                extra={"request_id": request_id, "method": scope["method"], "path": scope["path"]},
            )
            return

        default_html = get_active_render_mode() in HTML_RENDER_MODES
        use_html_error = _prefers_html_error(
            extract_header(scope, b"accept"),
            default_html=default_html,
        )

        if isinstance(exc, HTTPException):
            if exc.status_code >= 500:
                self.logger.error(
                    "HTTP %d exception during HTTP request: %s",
                    exc.status_code,
                    exc.detail,
                    extra={
                        "request_id": request_id,
                        "method": scope["method"],
                        "path": scope["path"],
                        "status_code": exc.status_code,
                        "error_code": exc.error_code,
                    },
                    exc_info=exc,
                )
            extra_headers = encode_headers(exc.headers)
            if use_html_error:
                html_body = render_html_error_page(
                    exc.status_code,
                    exc.detail,
                    code=exc.error_code,
                    request_id=request_id,
                    errors=exc.errors,
                )
                await send_html_bytes(
                    send,
                    exc.status_code,
                    html_body,
                    extra_headers=extra_headers,
                )
                return
            body = serialize_error(
                exc.status_code,
                exc.detail,
                code=exc.error_code,
                request_id=request_id,
                errors=exc.errors,
            )
            await send_json_bytes(
                send,
                exc.status_code,
                body,
                extra_headers=extra_headers,
            )
            return

        self.logger.exception(
            "Unhandled exception during HTTP request",
            extra={"request_id": request_id, "method": scope["method"], "path": scope["path"]},
            exc_info=exc,
        )
        status_500_handler = self._status_handlers.get(500)
        if status_500_handler is not None:
            try:
                await status_500_handler(scope, receive, exc, send)
                return
            except Exception as handler_exc:
                if resp_state is not None and resp_state.started:
                    if not resp_state.error_logged:
                        resp_state.error_logged = True
                        self.logger.exception(
                            "Custom 500 exception handler failed after response started",
                            extra={
                                "request_id": request_id,
                                "method": scope["method"],
                                "path": scope["path"],
                            },
                            exc_info=handler_exc,
                        )
                    raise handler_exc
                self.logger.exception(
                    "Custom 500 exception handler failed",
                    extra={
                        "request_id": request_id,
                        "method": scope["method"],
                        "path": scope["path"],
                    },
                    exc_info=handler_exc,
                )
                exc = handler_exc

        debug_detail = f"{type(exc).__name__}: {exc}" if self.config.expose_error_details else None
        if use_html_error:
            html_body = render_html_error_page(
                500,
                "Internal Server Error",
                code="internal_server_error",
                request_id=request_id,
                debug_detail=debug_detail,
            )
            await send_html_bytes(send, 500, html_body)
            return
        body = serialize_error(
            500,
            "Internal Server Error",
            code="internal_server_error",
            request_id=request_id,
            debug_detail=debug_detail,
        )
        await send_json_bytes(send, 500, body)
