"""Instance-scoped Router for grouping route prefixes, tags, and handlers."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from shetabpy.core.metadata import RenderMode, RouteMetadata
from shetabpy.exceptions import RouteValidationError
from shetabpy.routing.decorators import RouteDecorator, get_route_metadata, route
from shetabpy.routing.matching import join_paths


@dataclass(frozen=True, slots=True)
class RouterEntry:
    """A handler bound to resolved prefix and tags inside a Router."""

    prefix: str
    tags: tuple[str, ...]
    handler: Callable[..., object]
    metadata: RouteMetadata


class Router:
    """Composable, instance-local route collection with zero global state."""

    def __init__(self, prefix: str = "", *, tags: Sequence[str] = ()) -> None:
        if prefix and not prefix.startswith("/"):
            raise RouteValidationError(f"Router prefix must start with '/': {prefix!r}")
        self.prefix: str = prefix
        self.tags: tuple[str, ...] = tuple(tags)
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
        )

    def iter_entries(
        self,
        parent_prefix: str = "",
        parent_tags: tuple[str, ...] = (),
    ) -> tuple[RouterEntry, ...]:
        """Yield all route entries under this router with merged prefixes and tags."""
        combined_prefix = join_paths(parent_prefix, self.prefix or "/")
        if combined_prefix == "/":
            combined_prefix = ""
        combined_tags = (*parent_tags, *self.tags)

        entries: list[RouterEntry] = []
        for handler in self._handlers:
            for meta in get_route_metadata(handler):
                entries.append(
                    RouterEntry(
                        prefix=combined_prefix,
                        tags=combined_tags,
                        handler=handler,
                        metadata=meta,
                    )
                )
        for child in self._children:
            entries.extend(child.iter_entries(combined_prefix, combined_tags))
        return tuple(entries)

    def entry_handler(self, index: int) -> Callable[..., object]:
        """Return the handler callable at *index* in iter_entries()."""
        return self.iter_entries()[index].handler
