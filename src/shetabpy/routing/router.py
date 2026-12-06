"""Instance-scoped Router for grouping route prefixes, tags, and handlers."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from shetabpy.core.metadata import (
    AuthMetadata,
    RateLimitMetadata,
    RenderMode,
    ResponseSpec,
    RouteMetadata,
)
from shetabpy.exceptions import RouteValidationError
from shetabpy.http.middleware import Middleware, get_middleware_metadata
from shetabpy.http.security import merge_auth_metadata
from shetabpy.routing.decorators import (
    ResponsesInput,
    RouteDecorator,
    get_route_metadata,
    merge_responses,
    normalize_api_version,
    normalize_responses,
    route,
)
from shetabpy.routing.matching import join_paths


@dataclass(frozen=True, slots=True)
class RouterEntry:
    """A handler bound to resolved prefix, tags, version, auth, and middlewares inside a Router."""

    prefix: str
    tags: tuple[str, ...]
    handler: Callable[..., object]
    metadata: RouteMetadata
    version: str | None = None
    include_in_schema: bool | None = None
    responses: tuple[ResponseSpec, ...] = ()
    middlewares: tuple[Middleware, ...] = ()
    auth: AuthMetadata | None = None
    is_public: bool = False
    rate_limits: tuple[RateLimitMetadata, ...] = ()
    csrf: bool | None = None


class Router:
    """Composable, instance-local route collection with zero global state."""

    def __init__(
        self,
        prefix: str = "",
        *,
        tags: Sequence[str] = (),
        version: str | int | None = None,
        include_in_schema: bool | None = None,
        responses: ResponsesInput = None,
        middlewares: Sequence[Middleware] = (),
        auth: AuthMetadata | None = None,
        public: bool = False,
        csrf: bool | None = None,
        rate_limits: Sequence[RateLimitMetadata] = (),
    ) -> None:
        if prefix and not prefix.startswith("/"):
            raise RouteValidationError(f"Router prefix must start with '/': {prefix!r}")
        if auth is not None and public:
            raise RouteValidationError("Router cannot combine both `auth=` and `public=True`.")
        for mw in middlewares:
            if not callable(mw):
                raise RouteValidationError(f"Middleware {mw!r} is not callable.")
        self.prefix: str = prefix
        self.tags: tuple[str, ...] = tuple(tags)
        self.version: str | None = normalize_api_version(version)
        self.include_in_schema: bool | None = include_in_schema
        self.responses: tuple[ResponseSpec, ...] = normalize_responses(responses)
        self.middlewares: tuple[Middleware, ...] = tuple(middlewares)
        self.auth: AuthMetadata | None = auth
        self.is_public: bool = public
        self.csrf: bool | None = csrf
        self.rate_limits: tuple[RateLimitMetadata, ...] = tuple(rate_limits)
        self._handlers: list[Callable[..., object]] = []
        self._children: list[Router] = []

    def add_route(self, handler: Callable[..., object]) -> Callable[..., object]:
        """Register a handler already decorated with @GET/@POST/etc. on this router."""
        if not get_route_metadata(handler):
            raise RouteValidationError(
                f"Handler {handler.__qualname__!r} has no route metadata decorator."
            )
        self._handlers.append(handler)
        return handler

    def include_router(self, router: Router) -> None:
        """Mount a child Router under this router's prefix and tags."""
        if router is self:
            raise RouteValidationError("A Router cannot include itself.")
        self._children.append(router)

    def _make_decorator(
        self,
        method: str,
        path: str,
        *,
        status_code: int = 200,
        name: str | None = None,
        tags: Sequence[str] = (),
        summary: str | None = None,
        description: str | None = None,
        deprecated: bool = False,
        render: RenderMode | None = None,
        static_paths: Callable[..., object] | None = None,
        version: str | int | None = None,
        include_in_schema: bool | None = None,
        responses: ResponsesInput = None,
        middlewares: Sequence[Middleware] = (),
    ) -> RouteDecorator:
        base_decorator = route(
            method,
            path,
            status_code=status_code,
            name=name,
            tags=tags,
            summary=summary,
            description=description,
            deprecated=deprecated,
            render=render,
            static_paths=static_paths,
            version=version,
            include_in_schema=include_in_schema,
            responses=responses,
            middlewares=middlewares,
        )

        def decorator[TFunc: Callable[..., object]](func: TFunc) -> TFunc:
            decorated = base_decorator(func)
            self._handlers.append(decorated)
            return decorated

        return decorator

    def get(
        self,
        path: str,
        *,
        status_code: int = 200,
        name: str | None = None,
        tags: Sequence[str] = (),
        summary: str | None = None,
        description: str | None = None,
        deprecated: bool = False,
        render: RenderMode | None = None,
        static_paths: Callable[..., object] | None = None,
        version: str | int | None = None,
        include_in_schema: bool | None = None,
        responses: ResponsesInput = None,
        middlewares: Sequence[Middleware] = (),
    ) -> RouteDecorator:
        """Register a GET route on this router."""
        return self._make_decorator(
            "GET",
            path,
            status_code=status_code,
            name=name,
            tags=tuple(tags),
            summary=summary,
            description=description,
            deprecated=deprecated,
            render=render,
            static_paths=static_paths,
            version=version,
            include_in_schema=include_in_schema,
            responses=responses,
            middlewares=middlewares,
        )

    def head(
        self,
        path: str,
        *,
        status_code: int = 200,
        name: str | None = None,
        tags: Sequence[str] = (),
        summary: str | None = None,
        description: str | None = None,
        deprecated: bool = False,
        render: RenderMode | None = None,
        version: str | int | None = None,
        include_in_schema: bool | None = None,
        responses: ResponsesInput = None,
        middlewares: Sequence[Middleware] = (),
    ) -> RouteDecorator:
        """Register a HEAD route on this router."""
        return self._make_decorator(
            "HEAD",
            path,
            status_code=status_code,
            name=name,
            tags=tuple(tags),
            summary=summary,
            description=description,
            deprecated=deprecated,
            render=render,
            version=version,
            include_in_schema=include_in_schema,
            responses=responses,
            middlewares=middlewares,
        )

    def post(
        self,
        path: str,
        *,
        status_code: int = 200,
        name: str | None = None,
        tags: Sequence[str] = (),
        summary: str | None = None,
        description: str | None = None,
        deprecated: bool = False,
        render: RenderMode | None = None,
        version: str | int | None = None,
        include_in_schema: bool | None = None,
        responses: ResponsesInput = None,
        middlewares: Sequence[Middleware] = (),
    ) -> RouteDecorator:
        """Register a POST route on this router."""
        return self._make_decorator(
            "POST",
            path,
            status_code=status_code,
            name=name,
            tags=tuple(tags),
            summary=summary,
            description=description,
            deprecated=deprecated,
            render=render,
            version=version,
            include_in_schema=include_in_schema,
            responses=responses,
            middlewares=middlewares,
        )

    def put(
        self,
        path: str,
        *,
        status_code: int = 200,
        name: str | None = None,
        tags: Sequence[str] = (),
        summary: str | None = None,
        description: str | None = None,
        deprecated: bool = False,
        render: RenderMode | None = None,
        version: str | int | None = None,
        include_in_schema: bool | None = None,
        responses: ResponsesInput = None,
        middlewares: Sequence[Middleware] = (),
    ) -> RouteDecorator:
        """Register a PUT route on this router."""
        return self._make_decorator(
            "PUT",
            path,
            status_code=status_code,
            name=name,
            tags=tuple(tags),
            summary=summary,
            description=description,
            deprecated=deprecated,
            render=render,
            version=version,
            include_in_schema=include_in_schema,
            responses=responses,
            middlewares=middlewares,
        )

    def patch(
        self,
        path: str,
        *,
        status_code: int = 200,
        name: str | None = None,
        tags: Sequence[str] = (),
        summary: str | None = None,
        description: str | None = None,
        deprecated: bool = False,
        render: RenderMode | None = None,
        version: str | int | None = None,
        include_in_schema: bool | None = None,
        responses: ResponsesInput = None,
        middlewares: Sequence[Middleware] = (),
    ) -> RouteDecorator:
        """Register a PATCH route on this router."""
        return self._make_decorator(
            "PATCH",
            path,
            status_code=status_code,
            name=name,
            tags=tuple(tags),
            summary=summary,
            description=description,
            deprecated=deprecated,
            render=render,
            version=version,
            include_in_schema=include_in_schema,
            responses=responses,
            middlewares=middlewares,
        )

    def delete(
        self,
        path: str,
        *,
        status_code: int = 200,
        name: str | None = None,
        tags: Sequence[str] = (),
        summary: str | None = None,
        description: str | None = None,
        deprecated: bool = False,
        render: RenderMode | None = None,
        version: str | int | None = None,
        include_in_schema: bool | None = None,
        responses: ResponsesInput = None,
        middlewares: Sequence[Middleware] = (),
    ) -> RouteDecorator:
        """Register a DELETE route on this router."""
        return self._make_decorator(
            "DELETE",
            path,
            status_code=status_code,
            name=name,
            tags=tuple(tags),
            summary=summary,
            description=description,
            deprecated=deprecated,
            render=render,
            version=version,
            include_in_schema=include_in_schema,
            responses=responses,
            middlewares=middlewares,
        )

    def iter_entries(
        self,
        parent_prefix: str = "",
        parent_tags: tuple[str, ...] = (),
        parent_version: str | None = None,
        parent_include_in_schema: bool | None = None,
        parent_responses: tuple[ResponseSpec, ...] = (),
        parent_middlewares: tuple[Middleware, ...] = (),
        parent_auth: AuthMetadata | None = None,
        parent_is_public: bool = False,
        parent_rate_limits: tuple[RateLimitMetadata, ...] = (),
        parent_csrf: bool | None = None,
    ) -> tuple[RouterEntry, ...]:
        """Yield all route entries under this router with merged prefixes, tags, and options."""
        combined_prefix = join_paths(parent_prefix, self.prefix or "/")
        if combined_prefix == "/":
            combined_prefix = ""
        combined_tags = (*parent_tags, *self.tags)
        effective_version = self.version if self.version is not None else parent_version
        effective_include = (
            self.include_in_schema
            if self.include_in_schema is not None
            else parent_include_in_schema
        )
        combined_responses = merge_responses(parent_responses, self.responses)
        combined_middlewares = (*parent_middlewares, *self.middlewares)
        if self.is_public:
            effective_auth: AuthMetadata | None = None
            effective_public = True
        elif self.auth is not None:
            effective_auth = merge_auth_metadata(parent_auth, self.auth)
            effective_public = False
        else:
            effective_auth = parent_auth
            effective_public = parent_is_public
        combined_rate_limits = self.rate_limits if self.rate_limits else parent_rate_limits
        effective_csrf = self.csrf if self.csrf is not None else parent_csrf

        entries: list[RouterEntry] = []
        for handler in self._handlers:
            for meta in get_route_metadata(handler):
                entries.append(
                    RouterEntry(
                        prefix=combined_prefix,
                        tags=combined_tags,
                        handler=handler,
                        metadata=meta,
                        version=effective_version,
                        include_in_schema=effective_include,
                        responses=combined_responses,
                        middlewares=combined_middlewares,
                        auth=effective_auth,
                        is_public=effective_public,
                        rate_limits=combined_rate_limits,
                        csrf=effective_csrf,
                    )
                )
        for child in self._children:
            entries.extend(
                child.iter_entries(
                    combined_prefix,
                    combined_tags,
                    parent_version=effective_version,
                    parent_include_in_schema=effective_include,
                    parent_responses=combined_responses,
                    parent_middlewares=combined_middlewares,
                    parent_auth=effective_auth,
                    parent_is_public=effective_public,
                    parent_rate_limits=combined_rate_limits,
                    parent_csrf=effective_csrf,
                )
            )
        return tuple(entries)

    def entry_handler(self, index: int) -> Callable[..., object]:
        """Return the handler callable at *index* in iter_entries()."""
        return self.iter_entries()[index].handler

    def entry_middlewares(self, index: int) -> tuple[Middleware, ...]:
        """Return the resolved ASGI middleware tuple for the entry at *index*."""
        entry = self.iter_entries()[index]
        return (
            *entry.middlewares,
            *get_middleware_metadata(entry.handler),
            *entry.metadata.middlewares,
        )
