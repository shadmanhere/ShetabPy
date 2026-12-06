"""Metadata-only decorators for declarative routing with zero global mutable state."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Protocol, cast

from shetabpy.core.metadata import (
    CONTROLLER_META_ATTR,
    ROUTE_META_ATTR,
    VALID_HTTP_METHODS,
    VALID_RENDER_MODES,
    VERSION_META_ATTR,
    ControllerMetadata,
    HTTPMethod,
    RenderMode,
    ResponseSpec,
    RouteMetadata,
    VersionMetadata,
)
from shetabpy.exceptions import RouteValidationError
from shetabpy.http.middleware import Middleware

_VERSION_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

ResponsesInput = Mapping[int, object] | Sequence[ResponseSpec] | None


class RouteDecorator(Protocol):
    """Protocol preserving the decorated function's exact static type signature."""

    def __call__[TFunc: Callable[..., object]](self, func: TFunc) -> TFunc: ...


class ControllerDecorator(Protocol):
    """Protocol preserving the decorated controller class's exact static type."""

    def __call__[TCls: type[object]](self, cls: TCls) -> TCls: ...


class VersionDecorator(Protocol):
    """Protocol preserving the decorated route or controller's exact static type."""

    def __call__[TTarget: Callable[..., object]](self, target: TTarget) -> TTarget: ...


def normalize_api_version(version: str | int | None) -> str | None:
    """Normalize and validate an API version string or integer (e.g. 1 -> 'v1')."""
    if version is None:
        return None
    raw_obj = cast("object", version)
    if isinstance(raw_obj, bool):
        raise RouteValidationError("API version cannot be a boolean.")
    if isinstance(raw_obj, int):
        raw = str(raw_obj)
    elif isinstance(raw_obj, str):
        raw = raw_obj
    else:
        raise RouteValidationError(f"Invalid API version {version!r}. Expected str or int.")
    cleaned = raw.strip().strip("/")
    if not cleaned or ".." in cleaned or not _VERSION_SEGMENT_RE.match(cleaned):
        raise RouteValidationError(
            f"Invalid API version {version!r}. Expected a single segment such as 'v1' or '1'."
        )
    if cleaned[0].isdigit():
        return f"v{cleaned}"
    if len(cleaned) >= 2 and cleaned[0] == "V" and cleaned[1].isdigit():
        return f"v{cleaned[1:]}"
    return cleaned


def _validate_response_spec(spec: ResponseSpec) -> ResponseSpec:
    raw_code = cast("object", spec.status_code)
    if isinstance(raw_code, bool) or not isinstance(raw_code, int):
        raise RouteValidationError(
            f"Invalid response status code {spec.status_code!r}. Expected integer 100..599."
        )
    if spec.status_code < 100 or spec.status_code > 599:
        raise RouteValidationError(
            f"Invalid HTTP response status_code {spec.status_code}. Expected 100..599."
        )
    if (
        not spec.media_type
        or not spec.media_type.strip()
        or "\r" in spec.media_type
        or "\n" in spec.media_type
        or "\x00" in spec.media_type
    ):
        raise RouteValidationError(
            f"Invalid response media_type {spec.media_type!r} for status {spec.status_code}."
        )
    return spec


def normalize_responses(responses: ResponsesInput) -> tuple[ResponseSpec, ...]:
    """Validate and normalize additional OpenAPI response specifications."""
    if responses is None:
        return ()
    raw_responses = cast("object", responses)
    specs_by_code: dict[int, ResponseSpec] = {}
    if isinstance(raw_responses, Mapping):
        mapping_responses = cast("Mapping[object, object]", raw_responses)
        for raw_code, raw_val in mapping_responses.items():
            if isinstance(raw_code, bool) or not isinstance(raw_code, int):
                raise RouteValidationError(
                    f"Invalid response status code key {raw_code!r}. Expected integer 100..599."
                )
            if raw_code < 100 or raw_code > 599:
                raise RouteValidationError(
                    f"Invalid HTTP response status_code {raw_code}. Expected 100..599."
                )
            if isinstance(raw_val, ResponseSpec):
                if raw_val.status_code != raw_code:
                    raise RouteValidationError(
                        f"ResponseSpec status_code {raw_val.status_code} does not match "
                        f"mapping key {raw_code}."
                    )
                spec = _validate_response_spec(raw_val)
            else:
                spec = _validate_response_spec(ResponseSpec(status_code=raw_code, model=raw_val))
            specs_by_code[raw_code] = spec
    elif isinstance(raw_responses, Sequence) and not isinstance(raw_responses, (str, bytes)):
        seq_responses = cast("Sequence[object]", raw_responses)
        for item in seq_responses:
            if not isinstance(item, ResponseSpec):
                raise RouteValidationError(
                    f"Expected ResponseSpec items in responses sequence, got {item!r}."
                )
            spec = _validate_response_spec(item)
            if spec.status_code in specs_by_code:
                raise RouteValidationError(
                    f"Duplicate response status code {spec.status_code} in responses."
                )
            specs_by_code[spec.status_code] = spec
    else:
        raise RouteValidationError(
            f"Invalid responses specification {responses!r}. "
            "Expected Mapping[int, Model] or Sequence[ResponseSpec]."
        )
    return tuple(specs_by_code[code] for code in sorted(specs_by_code))


def merge_responses(
    parent: tuple[ResponseSpec, ...],
    child: tuple[ResponseSpec, ...],
) -> tuple[ResponseSpec, ...]:
    """Merge parent and child response specifications (child overrides parent by status code)."""
    if not parent:
        return child
    if not child:
        return parent
    merged: dict[int, ResponseSpec] = {spec.status_code: spec for spec in parent}
    for spec in child:
        merged[spec.status_code] = spec
    return tuple(merged[code] for code in sorted(merged))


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


def _validate_middlewares(middlewares: Sequence[Middleware]) -> tuple[Middleware, ...]:
    if not middlewares:
        return ()
    for mw in middlewares:
        if not callable(mw):
            raise RouteValidationError(f"Middleware {mw!r} is not callable.")
    return tuple(middlewares)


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
    version: str | int | None = None,
    include_in_schema: bool | None = None,
    responses: ResponsesInput = None,
    middlewares: Sequence[Middleware] = (),
) -> RouteDecorator:
    """Attach immutable RouteMetadata to a handler function without mutating global state."""
    validated_method = _validate_http_method(method)
    validated_render = _validate_render_mode(render)
    normalized_version = normalize_api_version(version)
    normalized_responses = normalize_responses(responses)
    validated_middlewares = _validate_middlewares(middlewares)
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
        version=normalized_version,
        include_in_schema=include_in_schema,
        responses=normalized_responses,
        middlewares=validated_middlewares,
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
    version: str | int | None = None,
    include_in_schema: bool | None = None,
    responses: ResponsesInput = None,
    middlewares: Sequence[Middleware] = (),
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
        version=version,
        include_in_schema=include_in_schema,
        responses=responses,
        middlewares=middlewares,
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
    version: str | int | None = None,
    include_in_schema: bool | None = None,
    responses: ResponsesInput = None,
    middlewares: Sequence[Middleware] = (),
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
        version=version,
        include_in_schema=include_in_schema,
        responses=responses,
        middlewares=middlewares,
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
    version: str | int | None = None,
    include_in_schema: bool | None = None,
    responses: ResponsesInput = None,
    middlewares: Sequence[Middleware] = (),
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
        version=version,
        include_in_schema=include_in_schema,
        responses=responses,
        middlewares=middlewares,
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
    version: str | int | None = None,
    include_in_schema: bool | None = None,
    responses: ResponsesInput = None,
    middlewares: Sequence[Middleware] = (),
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
        version=version,
        include_in_schema=include_in_schema,
        responses=responses,
        middlewares=middlewares,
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
    version: str | int | None = None,
    include_in_schema: bool | None = None,
    responses: ResponsesInput = None,
    middlewares: Sequence[Middleware] = (),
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
        version=version,
        include_in_schema=include_in_schema,
        responses=responses,
        middlewares=middlewares,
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
    version: str | int | None = None,
    include_in_schema: bool | None = None,
    responses: ResponsesInput = None,
    middlewares: Sequence[Middleware] = (),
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
        version=version,
        include_in_schema=include_in_schema,
        responses=responses,
        middlewares=middlewares,
    )


def Controller(
    prefix: str = "",
    *,
    tags: Sequence[str] = (),
    version: str | int | None = None,
    include_in_schema: bool | None = None,
    responses: ResponsesInput = None,
    middlewares: Sequence[Middleware] = (),
) -> ControllerDecorator:
    """Attach immutable ControllerMetadata to a class without mutating global state."""
    meta = ControllerMetadata(
        prefix=prefix,
        tags=tuple(tags),
        version=normalize_api_version(version),
        include_in_schema=include_in_schema,
        responses=normalize_responses(responses),
        middlewares=_validate_middlewares(middlewares),
    )

    def decorator[TCls: type[object]](cls: TCls) -> TCls:
        setattr(cls, CONTROLLER_META_ATTR, meta)
        return cls

    return decorator


def Version(version: str | int) -> VersionDecorator:
    """Attach immutable VersionMetadata to a route handler or @Controller class."""
    normalized = normalize_api_version(version)
    if normalized is None:
        raise RouteValidationError("API version cannot be None.")
    meta = VersionMetadata(version=normalized)

    def decorator[TTarget: Callable[..., object]](target: TTarget) -> TTarget:
        setattr(target, VERSION_META_ATTR, meta)
        return target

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


def get_version_metadata(obj: object) -> VersionMetadata | None:
    """Return attached VersionMetadata from *obj*, or None."""
    raw = getattr(obj, VERSION_META_ATTR, None)
    if isinstance(raw, VersionMetadata):
        return raw
    return None
