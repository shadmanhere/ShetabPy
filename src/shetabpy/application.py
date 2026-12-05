"""ShetabPy ASGI application entrypoint, middleware pipeline, DI, and exception dispatch."""

from __future__ import annotations

import itertools
import logging
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from types import TracebackType
from typing import cast
from uuid import uuid4

from shetabpy.config import ShetabConfig
from shetabpy.core.asgi import (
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
    build_application_components,
    compile_registry,
)
from shetabpy.core.context import (
    AppState,
    RequestContext,
    get_active_render_mode,
    reset_active_render_mode,
    reset_request_context,
    set_active_render_mode,
    set_request_context,
)
from shetabpy.core.discovery import discover_caller_module
from shetabpy.core.lifecycle import LifecycleHook, LifecycleManager
from shetabpy.core.metadata import HTML_RENDER_MODES, RouteDefinition
from shetabpy.di.container import DIContainer, OverrideHandle
from shetabpy.exceptions import (
    ConfigurationError,
    HTTPException,
    RouteValidationError,
    serialize_error,
)
from shetabpy.http.middleware import Middleware, build_middleware_chain
from shetabpy.http.security import (
    CORSConfig,
    SecurityHeadersConfig,
    body_size_limit_middleware,
    cors_middleware,
    security_headers_middleware,
)
from shetabpy.logging import configure_logging
from shetabpy.rendering.html import render_html_error_page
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

ExceptionHandler = Callable[[HTTPScope, Exception, Send], Awaitable[None]]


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
        auto_discover: bool = True,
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
        self._explicit_http_handler: bool = http_handler is not None
        self._functions: list[Callable[..., object]] = list(routes or ())
        self._controllers: list[type[object]] = list(controllers or ())
        self._routers: list[Router] = list(routers or ())
        self._services: list[type[object]] = list(services or ())
        self._providers: list[Callable[..., object]] = list(providers or ())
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
        self._react_pool: NodeSSRPool | None = None
        self._react_lifecycle_attached: bool = False
        self._compiled: CompiledApplication | None = None
        self._req_id_prefix: str = uuid4().hex[:16]
        self._req_counter: itertools.count[int] = itertools.count(1)
        self.container: DIContainer = container if container is not None else DIContainer()
        if self.container.graph.get(ShetabConfig) is None:
            self.container.graph.add_instance(ShetabConfig, self.config, replace=True)

        async def _di_startup() -> None:
            await self.container.startup()

        async def _di_shutdown() -> None:
            await self.container.shutdown()

        self.lifecycle.on_startup(_di_startup)
        self.lifecycle.on_shutdown(_di_shutdown)

        if http_handler is not None:
            self._http_handler: HTTPHandler = http_handler
        else:
            has_explicit_route_inputs = bool(
                self._scan_modules or self._functions or self._controllers or self._routers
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
            self._recompile_routes()

        self._pipeline: HTTPHandler = self._build_pipeline()

    def _build_pipeline(self) -> HTTPHandler:
        inner_chain: list[Middleware] = [
            body_size_limit_middleware(self.config.max_request_body_bytes),
            *self._middlewares,
        ]
        wrapped_handler = build_middleware_chain(self._http_handler, inner_chain)
        if self._cors_config is None and self._security_headers_config is None:
            return wrapped_handler

        async def _error_boundary(scope: HTTPScope, receive: Receive, send: Send) -> None:
            try:
                await wrapped_handler(scope, receive, send)
            except Exception as exc:
                request_id = extract_header(scope, b"x-request-id") or "-"
                await self._handle_exception(scope, exc, send, request_id)

        outer_chain: list[Middleware] = []
        if self._cors_config is not None:
            outer_chain.append(cors_middleware(self._cors_config))
        if self._security_headers_config is not None:
            outer_chain.append(security_headers_middleware(self._security_headers_config))
        return build_middleware_chain(_error_boundary, outer_chain)

    def _recompile_routes(self) -> None:
        registry, di_graph = build_application_components(
            scan=self._scan_modules,
            functions=self._functions,
            controllers=self._controllers,
            routers=self._routers,
            services=self._services,
            providers=self._providers,
            config=self.config,
            react_config=self._react_config,
        )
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
        )
        self._compiled = compiled
        self._http_handler = compiled.http_handler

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
            raise RouteValidationError(
                "Cannot call mount_static() when a custom http_handler was explicitly provided."
            )
        if self.lifecycle.state == "running":
            raise RouteValidationError("Cannot add static mounts while the application is running.")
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
            raise RouteValidationError("Cannot add middleware while the application is running.")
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
            raise RouteValidationError(
                "Cannot call add_service() when a custom http_handler was explicitly provided."
            )
        if self.lifecycle.state == "running":
            raise RouteValidationError(
                "Cannot modify DI services while the application is running."
            )
        self._services.append(service_cls)
        self._recompile_routes()
        self._pipeline = self._build_pipeline()
        return service_cls

    def add_provider(self, provider_fn: Callable[..., object]) -> Callable[..., object]:
        """Register an additional @Provider factory before startup."""
        if self._explicit_http_handler:
            raise RouteValidationError(
                "Cannot call add_provider() when a custom http_handler was explicitly provided."
            )
        if self.lifecycle.state == "running":
            raise RouteValidationError(
                "Cannot modify DI providers while the application is running."
            )
        self._providers.append(provider_fn)
        self._recompile_routes()
        self._pipeline = self._build_pipeline()
        return provider_fn

    def add_route(self, handler: Callable[..., object]) -> Callable[..., object]:
        """Register an additional decorated route handler before startup."""
        if self._explicit_http_handler:
            raise RouteValidationError(
                "Cannot call add_route() when a custom http_handler was explicitly provided."
            )
        if self.lifecycle.state == "running":
            raise RouteValidationError("Cannot modify routes while the application is running.")
        self._functions.append(handler)
        self._recompile_routes()
        self._pipeline = self._build_pipeline()
        return handler

    def include_router(self, router: Router) -> None:
        """Mount a Router onto this application before startup."""
        if self._explicit_http_handler:
            raise RouteValidationError(
                "Cannot call include_router() when a custom http_handler was explicitly provided."
            )
        if self.lifecycle.state == "running":
            raise RouteValidationError("Cannot modify routes while the application is running.")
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
        request_id: str | None = None
        for h_name, h_val in scope.get("headers", ()):
            if h_name.lower() == b"x-request-id":
                request_id = h_val.decode("latin-1")
                break
        if request_id is None:
            request_id = f"{self._req_id_prefix}{next(self._req_counter):016x}"
        context = RequestContext(
            request_id=request_id,
            method=scope["method"],
            path=scope["path"],
        )
        token = set_request_context(context)
        render_token = set_active_render_mode(self._render_registry.default_mode)
        try:
            await self._pipeline(scope, receive, send)
        except Exception as exc:
            await self._handle_exception(scope, exc, send, request_id)
        finally:
            reset_active_render_mode(render_token)
            reset_request_context(token)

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

        use_html_error = get_active_render_mode() in HTML_RENDER_MODES

        if isinstance(exc, HTTPException):
            extra_headers = encode_headers(exc.headers)
            if use_html_error:
                html_body = render_html_error_page(
                    exc.status_code,
                    exc.detail,
                    code=exc.error_code,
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
        debug_detail = f"{type(exc).__name__}: {exc}" if self.config.expose_error_details else None
        if use_html_error:
            html_body = render_html_error_page(
                500,
                "Internal Server Error",
                code="internal_server_error",
                debug_detail=debug_detail,
            )
            await send_html_bytes(send, 500, html_body)
            return
        body = serialize_error(
            500,
            "Internal Server Error",
            code="internal_server_error",
            debug_detail=debug_detail,
        )
        await send_json_bytes(send, 500, body)
