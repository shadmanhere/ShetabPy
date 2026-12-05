"""Metadata-only decorators for declarative routing with zero global mutable state."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Protocol, cast

from shetabpy.core.metadata import (
    CONTROLLER_META_ATTR,
    ROUTE_META_ATTR,
    VALID_HTTP_METHODS,
    VALID_RENDER_MODES,
    ControllerMetadata,
    HTTPMethod,
    RenderMode,
    RouteMetadata,
)
from shetabpy.exceptions import RouteValidationError


class RouteDecorator(Protocol):
    """Protocol preserving the decorated function's exact static type signature."""

    def __call__[TFunc: Callable[..., object]](self, func: TFunc) -> TFunc: ...


class ControllerDecorator(Protocol):
    """Protocol preserving the decorated controller class's exact static type."""

    def __call__[TCls: type[object]](self, cls: TCls) -> TCls: ...


def _validate_http_method(method: str) -> HTTPMethod:
    normalized = method.strip().upper()
    if normalized not in VALID_HTTP_METHODS:
        raise RouteValidationError(
            f"Invalid HTTP method {method!r}. Expected one of {sorted(VALID_HTTP_METHODS)}."
        )
    return cast("HTTPMethod", normalized)


def _validate_render_mode(render: str | None) -> RenderMode | None:
    if render is None:
        return None
    normalized = render.strip().lower()
    if normalized not in VALID_RENDER_MODES:
        raise RouteValidationError(
            f"Invalid render mode {render!r}. Expected one of {sorted(VALID_RENDER_MODES)}."
        )
    return cast("RenderMode", normalized)


def route(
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
    """Attach immutable RouteMetadata to a handler function without mutating global state."""
    validated_method = _validate_http_method(method)
    validated_render = _validate_render_mode(render)
    if static_paths is not None and validated_render != "ssg":
        raise RouteValidationError("static_paths can only be specified when render='ssg'.")
    if static_paths is not None and validated_method != "GET":
        raise RouteValidationError("static_paths is only supported on GET routes.")
    if validated_render == "ssg" and validated_method != "GET":
        raise RouteValidationError("render='ssg' is only supported on GET routes.")
    if status_code < 100 or status_code > 599:
        raise RouteValidationError(
            f"Invalid HTTP status_code {status_code} for route {validated_method} {path!r}."
        )
    meta = RouteMetadata(
        method=validated_method,
        path=path,
        status_code=status_code,
        name=name,
        tags=tuple(tags),
        summary=summary,
        description=description,
        deprecated=deprecated,
        render=validated_render,
        static_paths=static_paths,
    )

    def decorator[TFunc: Callable[..., object]](func: TFunc) -> TFunc:
        existing = get_route_metadata(func)
        setattr(func, ROUTE_META_ATTR, (meta, *existing))
        return func

    return decorator


def GET(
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
    """Declare an HTTP GET route."""
    return route(
        "GET",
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


def HEAD(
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
    """Declare an HTTP HEAD route."""
    return route(
        "HEAD",
        path,
        status_code=status_code,
        name=name,
        tags=tags,
        summary=summary,
        description=description,
        deprecated=deprecated,
        render=render,
    )


def POST(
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
    """Declare an HTTP POST route."""
    return route(
        "POST",
        path,
        status_code=status_code,
        name=name,
        tags=tags,
        summary=summary,
        description=description,
        deprecated=deprecated,
        render=render,
    )


def PUT(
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
    """Declare an HTTP PUT route."""
    return route(
        "PUT",
        path,
        status_code=status_code,
        name=name,
        tags=tags,
        summary=summary,
        description=description,
        deprecated=deprecated,
        render=render,
    )


def PATCH(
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
    """Declare an HTTP PATCH route."""
    return route(
        "PATCH",
        path,
        status_code=status_code,
        name=name,
        tags=tags,
        summary=summary,
        description=description,
        deprecated=deprecated,
        render=render,
    )


def DELETE(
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
    """Declare an HTTP DELETE route."""
    return route(
        "DELETE",
        path,
        status_code=status_code,
        name=name,
        tags=tags,
        summary=summary,
        description=description,
        deprecated=deprecated,
        render=render,
    )


def Controller(prefix: str = "", *, tags: Sequence[str] = ()) -> ControllerDecorator:
    """Attach immutable ControllerMetadata to a class without mutating global state."""
    meta = ControllerMetadata(prefix=prefix, tags=tuple(tags))

    def decorator[TCls: type[object]](cls: TCls) -> TCls:
        setattr(cls, CONTROLLER_META_ATTR, meta)
        return cls

    return decorator


def get_route_metadata(obj: object) -> tuple[RouteMetadata, ...]:
    """Return attached RouteMetadata entries from *obj*, or an empty tuple."""
    raw = getattr(obj, ROUTE_META_ATTR, None)
    if isinstance(raw, tuple):
        return tuple(
            item for item in cast("tuple[object, ...]", raw) if isinstance(item, RouteMetadata)
        )
    if isinstance(raw, RouteMetadata):
        return (raw,)
    return ()


def get_controller_metadata(obj: object) -> ControllerMetadata | None:
    """Return attached ControllerMetadata from *obj*, or None."""
    raw = getattr(obj, CONTROLLER_META_ATTR, None)
    if isinstance(raw, ControllerMetadata):
        return raw
    return None
