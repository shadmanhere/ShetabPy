"""Route signature validation, conflict detection, and frozen RouteRegistry."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Sequence
from pathlib import Path
from types import UnionType
from typing import Annotated, Literal, Union, cast, get_args, get_origin, get_type_hints
from uuid import UUID

from pydantic import BaseModel, TypeAdapter

from shetabpy.core.metadata import (
    HTML_RENDER_MODES,
    AuthMetadata,
    CacheControlMetadata,
    ParamSpec,
    RateLimitMetadata,
    ResponseSpec,
    RouteDefinition,
    RouteMetadata,
    get_csrf_metadata,
    get_rate_limit_metadata,
    get_server_cache_metadata,
    get_transactional_metadata,
    is_async_session_token,
    is_csrf_exempt_target,
)
from shetabpy.di.scopes import extract_inject_type
from shetabpy.exceptions import DuplicateRouteError, RouteValidationError
from shetabpy.http.middleware import Middleware, get_middleware_metadata
from shetabpy.http.multipart import UploadedFile
from shetabpy.http.params import Cookie, File, Form, Header, Query
from shetabpy.http.request import Request
from shetabpy.http.response import Response
from shetabpy.http.security import get_auth_metadata, is_public_target, merge_auth_metadata
from shetabpy.rendering.html import SafeHTML
from shetabpy.rendering.react.types import React
from shetabpy.rendering.templates.engine import Template
from shetabpy.rendering.types import RenderResult
from shetabpy.routing.decorators import (
    get_cache_control_metadata,
    get_controller_metadata,
    get_response_header_metadata,
    get_route_metadata,
    get_version_metadata,
    merge_responses,
)
from shetabpy.routing.matching import (
    RouteMatcher,
    extract_path_param_names,
    join_paths,
    structural_path_key,
)
from shetabpy.routing.router import Router

SUPPORTED_SCALAR_TYPES: frozenset[type[object]] = frozenset({str, int, float, bool, UUID})


def _unwrap_annotated(annotation: object) -> object:
    current = annotation
    while get_origin(current) is Annotated:
        args = get_args(current)
        if not args:
            break
        current = args[0]
    return current


def _is_supported_scalar(annotation: object) -> bool:
    unwrapped = _unwrap_annotated(annotation)
    return isinstance(unwrapped, type) and unwrapped in SUPPORTED_SCALAR_TYPES


def _is_optional_scalar(annotation: object) -> tuple[bool, type[object] | None]:
    unwrapped = _unwrap_annotated(annotation)
    if isinstance(unwrapped, type) and unwrapped in SUPPORTED_SCALAR_TYPES:
        return (True, unwrapped)
    origin = get_origin(unwrapped)
    if origin in (Union, UnionType):
        args = get_args(unwrapped)
        non_none = [arg for arg in args if arg is not type(None)]
        if (
            len(args) == 2
            and len(non_none) == 1
            and isinstance(non_none[0], type)
            and non_none[0] in SUPPORTED_SCALAR_TYPES
        ):
            return (True, non_none[0])
    return (False, None)


def _is_body_model(annotation: object) -> bool:
    unwrapped = _unwrap_annotated(annotation)
    return isinstance(unwrapped, type) and issubclass(unwrapped, BaseModel)


def _is_response_type(annotation: object) -> bool:
    unwrapped = _unwrap_annotated(annotation)
    if isinstance(unwrapped, type) and issubclass(unwrapped, Response):
        return True
    origin = get_origin(unwrapped)
    if origin in (Union, UnionType):
        args = get_args(unwrapped)
        return bool(args) and all(_is_response_type(arg) for arg in args)
    return False


def _is_python_html_return_type(annotation: object) -> bool:
    unwrapped = _unwrap_annotated(annotation)
    if isinstance(unwrapped, type) and issubclass(unwrapped, (Response, SafeHTML)):
        return True
    origin = get_origin(unwrapped)
    if origin in (Union, UnionType):
        args = get_args(unwrapped)
        return bool(args) and all(_is_python_html_return_type(arg) for arg in args)
    return False


def _is_template_return_type(annotation: object) -> bool:
    unwrapped = _unwrap_annotated(annotation)
    if isinstance(unwrapped, type) and issubclass(unwrapped, (Response, Template)):
        return True
    origin = get_origin(unwrapped)
    if origin in (Union, UnionType):
        args = get_args(unwrapped)
        return bool(args) and all(_is_template_return_type(arg) for arg in args)
    return False


def _is_react_return_type(annotation: object) -> bool:
    unwrapped = _unwrap_annotated(annotation)
    if isinstance(unwrapped, type) and issubclass(unwrapped, (Response, React)):
        return True
    origin = get_origin(unwrapped)
    if origin in (Union, UnionType):
        args = get_args(unwrapped)
        return bool(args) and all(_is_react_return_type(arg) for arg in args)
    return False


def _is_render_return_type(annotation: object) -> bool:
    unwrapped = _unwrap_annotated(annotation)
    if isinstance(unwrapped, type) and issubclass(unwrapped, (Response, SafeHTML, RenderResult)):
        return True
    origin = get_origin(unwrapped)
    if origin in (Union, UnionType):
        args = get_args(unwrapped)
        return bool(args) and all(_is_render_return_type(arg) for arg in args)
    return False


def _extract_http_marker(
    annotation: object,
) -> tuple[Query | Header | Cookie | Form | File | None, object]:
    current = annotation
    while get_origin(current) is Annotated:
        args = get_args(current)
        if not args:
            break
        for meta in args[1:]:
            if isinstance(meta, (Query, Header, Cookie, Form, File)):
                return (meta, args[0])
        current = args[0]
    return (None, annotation)


def _is_uploaded_file_sequence(annotation: object) -> bool:
    unwrapped = _unwrap_annotated(annotation)
    origin = get_origin(unwrapped)
    if origin not in (list, Sequence):
        return False
    args = get_args(unwrapped)
    if len(args) != 1:
        return False
    return _unwrap_annotated(args[0]) is UploadedFile


def _inspect_file_annotation(annotation: object) -> tuple[bool, bool, bool]:
    """Return (is_file_type, is_multi, allows_none) for an annotation."""
    unwrapped = _unwrap_annotated(annotation)
    if unwrapped is UploadedFile:
        return (True, False, False)
    if _is_uploaded_file_sequence(unwrapped):
        return (True, True, False)
    origin = get_origin(unwrapped)
    if origin in (Union, UnionType):
        args = get_args(unwrapped)
        non_none = [arg for arg in args if arg is not type(None)]
        if len(args) == 2 and len(non_none) == 1:
            inner = _unwrap_annotated(non_none[0])
            if inner is UploadedFile:
                return (True, False, True)
            if _is_uploaded_file_sequence(inner):
                return (True, True, True)
    return (False, False, False)


def _relative_source_file(handler: Callable[..., object]) -> str | None:
    src = inspect.getsourcefile(handler)
    if src is None:
        return None
    try:
        resolved = Path(src).resolve()
        cwd = Path.cwd().resolve()
        if resolved.is_relative_to(cwd):
            return resolved.relative_to(cwd).as_posix()
    except OSError:
        return None
    return None


def _extract_controller_di_params(controller_cls: type[object]) -> tuple[ParamSpec, ...]:
    if controller_cls.__init__ is object.__init__:
        return ()
    sig = inspect.signature(controller_cls.__init__)
    try:
        hints = get_type_hints(controller_cls.__init__, include_extras=True)
    except Exception as exc:
        raise RouteValidationError(
            f"Failed to resolve constructor type hints for controller "
            f"{controller_cls.__qualname__!r}: {exc}"
        ) from exc

    params = list(sig.parameters.values())[1:]
    di_specs: list[ParamSpec] = []
    for param in params:
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        has_default = param.default is not inspect.Parameter.empty
        default_val = param.default if has_default else None
        if param.name not in hints:
            if has_default:
                continue
            raise RouteValidationError(
                f"Controller {controller_cls.__qualname__!r} requires constructor argument "
                f"{param.name!r}; annotate with Inject[T] or provide a default value."
            )
        is_inject, token = extract_inject_type(hints[param.name])
        if is_inject:
            di_specs.append(
                ParamSpec(
                    name=param.name,
                    kind="di",
                    annotation=token,
                    required=not has_default,
                    has_default=has_default,
                    default=default_val,
                )
            )
        elif not has_default:
            raise RouteValidationError(
                f"Controller {controller_cls.__qualname__!r} requires constructor argument "
                f"{param.name!r}; annotate with Inject[T] or provide a default value."
            )
    return tuple(di_specs)


def build_route_definition(
    handler: Callable[..., object],
    metadata: RouteMetadata,
    *,
    prefix: str = "",
    extra_tags: tuple[str, ...] = (),
    controller_cls: type[object] | None = None,
    router_module: str | None = None,
    router_name: str | None = None,
    router_entry_index: int | None = None,
    parent_version: str | None = None,
    parent_include_in_schema: bool | None = None,
    parent_responses: tuple[ResponseSpec, ...] = (),
    parent_auth: AuthMetadata | None = None,
    parent_is_public: bool = False,
    parent_middlewares: tuple[Middleware, ...] = (),
    parent_cache_control: CacheControlMetadata | None = None,
    parent_response_headers: tuple[tuple[str, str], ...] = (),
    parent_rate_limits: tuple[RateLimitMetadata, ...] = (),
    parent_csrf: bool | None = None,
) -> RouteDefinition:
    """Validate *handler* + *metadata* and produce an immutable RouteDefinition."""
    if not callable(handler):
        raise RouteValidationError(f"Route handler {handler!r} is not callable.")

    route_auth = get_auth_metadata(handler)
    route_public = is_public_target(handler)
    if route_auth is not None and route_public:
        raise RouteValidationError(
            f"Route {handler.__qualname__!r} cannot be decorated with both @Authorize and @Public."
        )
    if route_public:
        resolved_auth: AuthMetadata | None = None
        resolved_is_public = True
    elif route_auth is not None:
        resolved_auth = merge_auth_metadata(parent_auth, route_auth)
        resolved_is_public = False
    elif parent_is_public:
        resolved_auth = None
        resolved_is_public = True
    else:
        resolved_auth = parent_auth
        resolved_is_public = False

    route_rl = get_rate_limit_metadata(handler)
    resolved_rate_limits = route_rl if route_rl else parent_rate_limits

    route_csrf = get_csrf_metadata(handler)
    route_csrf_exempt = is_csrf_exempt_target(handler)
    if route_csrf is not None and route_csrf_exempt:
        raise RouteValidationError(
            f"Route {handler.__qualname__!r} cannot be decorated with both @Csrf and @CsrfExempt."
        )
    if route_csrf_exempt:
        resolved_csrf: bool | None = False
    elif route_csrf is not None:
        resolved_csrf = True
    else:
        resolved_csrf = parent_csrf

    resolved_middlewares = (
        *parent_middlewares,
        *get_middleware_metadata(handler),
        *metadata.middlewares,
    )

    controller_di_params: tuple[ParamSpec, ...] = ()
    if controller_cls is not None:
        controller_di_params = _extract_controller_di_params(controller_cls)

    func_ver = get_version_metadata(handler)
    if (
        metadata.version is not None
        and func_ver is not None
        and metadata.version != func_ver.version
    ):
        raise RouteValidationError(
            f"Conflicting API versions on route {handler.__qualname__!r}: "
            f"{metadata.version!r} vs {func_ver.version!r}."
        )
    route_version = (
        metadata.version
        if metadata.version is not None
        else (func_ver.version if func_ver is not None else None)
    )
    resolved_version = route_version if route_version is not None else parent_version

    base_path = join_paths(prefix, metadata.path)
    normalized_path = (
        join_paths(f"/{resolved_version}", base_path) if resolved_version is not None else base_path
    )
    path_param_names = extract_path_param_names(normalized_path)
    path_param_set = set(path_param_names)

    sig = inspect.signature(handler)
    try:
        hints = get_type_hints(handler, include_extras=True)
    except Exception as exc:
        raise RouteValidationError(
            f"Failed to resolve type hints for handler {handler.__qualname__!r}: {exc}"
        ) from exc

    params = list(sig.parameters.values())
    if controller_cls is not None:
        if not params or params[0].kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            raise RouteValidationError(
                f"Controller route method {handler.__qualname__!r} must accept 'self'."
            )
        params = params[1:]

    path_specs_by_name: dict[str, ParamSpec] = {}
    query_specs: list[ParamSpec] = []
    di_specs: list[ParamSpec] = []
    header_specs: list[ParamSpec] = []
    cookie_specs: list[ParamSpec] = []
    form_field_specs: list[ParamSpec] = []
    file_specs: list[ParamSpec] = []
    request_spec: ParamSpec | None = None
    body_spec: ParamSpec | None = None
    form_spec: ParamSpec | None = None

    for param in params:
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            raise RouteValidationError(
                f"Route {metadata.method} {normalized_path!r} ({handler.__qualname__}) "
                f"must not use *{param.name} variadic parameters."
            )
        if param.name not in hints:
            raise RouteValidationError(
                f"Parameter {param.name!r} in route {metadata.method} {normalized_path!r} "
                f"({handler.__qualname__}) is missing a type annotation."
            )

        annotation = hints[param.name]
        has_default = param.default is not inspect.Parameter.empty
        default_val = param.default if has_default else None
        is_inject, di_token = extract_inject_type(annotation)
        http_marker, marker_inner = _extract_http_marker(annotation)
        unwrapped_ann = _unwrap_annotated(annotation)

        if param.name in path_param_set:
            is_file_path_param, _, _ = _inspect_file_annotation(annotation)
            if (
                is_inject
                or http_marker is not None
                or unwrapped_ann is Request
                or is_file_path_param
            ):
                raise RouteValidationError(
                    f"Path parameter {param.name!r} in {metadata.method} {normalized_path!r} "
                    "cannot be annotated with Inject[T], Request, Query, Header, Cookie, Form, "
                    "File, or UploadedFile."
                )
            if not _is_supported_scalar(annotation):
                raise RouteValidationError(
                    f"Path parameter {param.name!r} in {metadata.method} {normalized_path!r} "
                    f"has unsupported type {annotation!r}. Supported: str, int, float, bool, UUID."
                )
            path_specs_by_name[param.name] = ParamSpec(
                name=param.name,
                kind="path",
                annotation=unwrapped_ann,
                required=True,
                has_default=has_default,
                default=default_val,
            )
        elif unwrapped_ann is Request:
            if request_spec is not None:
                raise RouteValidationError(
                    f"Route {metadata.method} {normalized_path!r} ({handler.__qualname__}) "
                    "declares multiple Request parameters."
                )
            request_spec = ParamSpec(
                name=param.name,
                kind="request",
                annotation=Request,
                required=True,
            )
        elif is_inject:
            di_specs.append(
                ParamSpec(
                    name=param.name,
                    kind="di",
                    annotation=di_token,
                    required=not has_default,
                    has_default=has_default,
                    default=default_val,
                )
            )
        elif isinstance(http_marker, Query):
            raw_alias = http_marker.alias
            if raw_alias is not None:
                stripped_alias = raw_alias.strip()
                if not stripped_alias:
                    raise RouteValidationError(
                        f"Query parameter {param.name!r} in {metadata.method} {normalized_path!r} "
                        "cannot have an empty alias."
                    )
            else:
                stripped_alias = None
            ok, scalar_type = _is_optional_scalar(marker_inner)
            if not ok or scalar_type is None:
                raise RouteValidationError(
                    f"Query parameter {param.name!r} in {metadata.method} {normalized_path!r} "
                    f"has unsupported type {marker_inner!r}."
                )
            unwrapped_inner = _unwrap_annotated(marker_inner)
            allows_none = get_origin(unwrapped_inner) in (Union, UnionType)
            query_specs.append(
                ParamSpec(
                    name=param.name,
                    kind="query",
                    annotation=scalar_type,
                    required=not has_default and not allows_none,
                    has_default=has_default,
                    default=default_val,
                    alias=stripped_alias,
                )
            )
        elif isinstance(http_marker, Header):
            ok, scalar_type = _is_optional_scalar(marker_inner)
            if not ok or scalar_type is None:
                raise RouteValidationError(
                    f"Header parameter {param.name!r} in {metadata.method} {normalized_path!r} "
                    f"has unsupported type {marker_inner!r}."
                )
            unwrapped_inner = _unwrap_annotated(marker_inner)
            allows_none = get_origin(unwrapped_inner) in (Union, UnionType)
            header_alias = (http_marker.alias or param.name.replace("_", "-")).lower()
            header_specs.append(
                ParamSpec(
                    name=param.name,
                    kind="header",
                    annotation=scalar_type,
                    required=not has_default and not allows_none,
                    has_default=has_default,
                    default=default_val,
                    alias=header_alias,
                )
            )
        elif isinstance(http_marker, Cookie):
            ok, scalar_type = _is_optional_scalar(marker_inner)
            if not ok or scalar_type is None:
                raise RouteValidationError(
                    f"Cookie parameter {param.name!r} in {metadata.method} {normalized_path!r} "
                    f"has unsupported type {marker_inner!r}."
                )
            unwrapped_inner = _unwrap_annotated(marker_inner)
            allows_none = get_origin(unwrapped_inner) in (Union, UnionType)
            cookie_alias = http_marker.alias or param.name
            cookie_specs.append(
                ParamSpec(
                    name=param.name,
                    kind="cookie",
                    annotation=scalar_type,
                    required=not has_default and not allows_none,
                    has_default=has_default,
                    default=default_val,
                    alias=cookie_alias,
                )
            )
        elif isinstance(http_marker, Form):
            if metadata.method in {"GET", "HEAD", "DELETE"}:
                raise RouteValidationError(
                    f"Route {metadata.method} {normalized_path!r} ({handler.__qualname__}) "
                    f"cannot declare a form parameter {param.name!r}."
                )
            if body_spec is not None:
                raise RouteValidationError(
                    f"Route {metadata.method} {normalized_path!r} ({handler.__qualname__}) "
                    "cannot combine JSON body and form parameters."
                )
            if _is_body_model(marker_inner):
                if form_spec is not None:
                    raise RouteValidationError(
                        f"Route {metadata.method} {normalized_path!r} ({handler.__qualname__}) "
                        "cannot combine multiple BaseModel form parameters."
                    )
                form_spec = ParamSpec(
                    name=param.name,
                    kind="form",
                    annotation=_unwrap_annotated(marker_inner),
                    required=not has_default,
                    has_default=has_default,
                    default=default_val,
                )
            else:
                ok, scalar_type = _is_optional_scalar(marker_inner)
                if not ok or scalar_type is None:
                    raise RouteValidationError(
                        f"Form parameter {param.name!r} in {metadata.method} {normalized_path!r} "
                        "must be a Pydantic BaseModel subclass or supported scalar type."
                    )
                raw_form_alias = http_marker.alias
                if raw_form_alias is not None:
                    stripped_form_alias = raw_form_alias.strip()
                    if not stripped_form_alias:
                        raise RouteValidationError(
                            f"Form parameter {param.name!r} in {metadata.method} "
                            f"{normalized_path!r} cannot have an empty alias."
                        )
                else:
                    stripped_form_alias = None
                unwrapped_inner = _unwrap_annotated(marker_inner)
                allows_none = get_origin(unwrapped_inner) in (Union, UnionType)
                form_field_specs.append(
                    ParamSpec(
                        name=param.name,
                        kind="form",
                        annotation=scalar_type,
                        required=not has_default and not allows_none,
                        has_default=has_default,
                        default=default_val,
                        alias=stripped_form_alias,
                    )
                )
        elif isinstance(http_marker, File) or _inspect_file_annotation(annotation)[0]:
            if metadata.method in {"GET", "HEAD", "DELETE"}:
                raise RouteValidationError(
                    f"Route {metadata.method} {normalized_path!r} ({handler.__qualname__}) "
                    f"cannot declare an UploadedFile parameter {param.name!r}."
                )
            if body_spec is not None:
                raise RouteValidationError(
                    f"Route {metadata.method} {normalized_path!r} ({handler.__qualname__}) "
                    "cannot combine UploadedFile with a JSON request body parameter."
                )
            file_target = marker_inner if isinstance(http_marker, File) else annotation
            is_file_type, is_multi, allows_none = _inspect_file_annotation(file_target)
            if not is_file_type:
                raise RouteValidationError(
                    f"File parameter {param.name!r} in {metadata.method} {normalized_path!r} "
                    f"must be UploadedFile, list[UploadedFile], or Optional thereof, "
                    f"got {file_target!r}."
                )
            file_alias = (
                http_marker.alias.strip()
                if isinstance(http_marker, File) and http_marker.alias is not None
                else None
            )
            file_max_bytes = http_marker.max_bytes if isinstance(http_marker, File) else None
            file_allowed_types = (
                tuple(http_marker.allowed_types) if isinstance(http_marker, File) else ()
            )
            file_specs.append(
                ParamSpec(
                    name=param.name,
                    kind="file",
                    annotation=UploadedFile,
                    required=not has_default and not allows_none,
                    has_default=has_default,
                    default=default_val,
                    alias=file_alias,
                    is_multi=is_multi,
                    max_bytes=file_max_bytes,
                    allowed_types=file_allowed_types,
                )
            )
        elif _is_body_model(annotation):
            if metadata.method in {"GET", "HEAD", "DELETE"}:
                raise RouteValidationError(
                    f"Route {metadata.method} {normalized_path!r} ({handler.__qualname__}) "
                    f"cannot declare a request body parameter {param.name!r}."
                )
            if body_spec is not None or form_spec is not None or form_field_specs or file_specs:
                raise RouteValidationError(
                    f"Route {metadata.method} {normalized_path!r} ({handler.__qualname__}) "
                    "declares multiple request body/form/file parameters."
                )
            body_spec = ParamSpec(
                name=param.name,
                kind="body",
                annotation=unwrapped_ann,
                required=not has_default,
                has_default=has_default,
                default=default_val,
            )
        else:
            ok, scalar_type = _is_optional_scalar(annotation)
            if not ok or scalar_type is None:
                raise RouteValidationError(
                    f"Parameter {param.name!r} in route {metadata.method} {normalized_path!r} "
                    f"({handler.__qualname__}) has unsupported type {annotation!r}."
                )
            unwrapped = _unwrap_annotated(annotation)
            allows_none = get_origin(unwrapped) in (Union, UnionType)
            query_specs.append(
                ParamSpec(
                    name=param.name,
                    kind="query",
                    annotation=scalar_type,
                    required=not has_default and not allows_none,
                    has_default=has_default,
                    default=default_val,
                )
            )

    missing_path_params = [name for name in path_param_names if name not in path_specs_by_name]
    if missing_path_params:
        raise RouteValidationError(
            f"Route {metadata.method} {normalized_path!r} ({handler.__qualname__}) is missing "
            f"function parameter(s) for path placeholder(s): {', '.join(missing_path_params)}."
        )

    seen_query_keys: set[str] = set()
    for q_spec in query_specs:
        wire_name = q_spec.alias or q_spec.name
        if wire_name in seen_query_keys:
            raise RouteValidationError(
                f"Duplicate query parameter wire name {wire_name!r} in route "
                f"{metadata.method} {normalized_path!r} ({handler.__qualname__})."
            )
        seen_query_keys.add(wire_name)

    seen_form_field_keys: set[str] = set()
    for ff_spec in form_field_specs:
        wire_name = ff_spec.alias or ff_spec.name
        if wire_name in seen_form_field_keys:
            raise RouteValidationError(
                f"Duplicate form field wire name {wire_name!r} in route "
                f"{metadata.method} {normalized_path!r} ({handler.__qualname__})."
            )
        seen_form_field_keys.add(wire_name)

    seen_file_keys: set[str] = set()
    for f_spec in file_specs:
        wire_name = f_spec.alias or f_spec.name
        if wire_name in seen_file_keys:
            raise RouteValidationError(
                f"Duplicate file parameter wire name {wire_name!r} in route "
                f"{metadata.method} {normalized_path!r} ({handler.__qualname__})."
            )
        seen_file_keys.add(wire_name)

    ordered_path_specs = tuple(path_specs_by_name[name] for name in path_param_names)

    if metadata.render == "ssg":
        if metadata.method != "GET":
            raise RouteValidationError("render='ssg' is only supported on GET routes.")
        if path_param_names and metadata.static_paths is None:
            raise RouteValidationError(
                f"Parameterized SSG route {normalized_path!r} ({handler.__qualname__}) "
                "must specify `static_paths=`."
            )
    elif metadata.static_paths is not None:
        raise RouteValidationError("static_paths can only be specified when render='ssg'.")

    return_annotation: object = hints.get("return", inspect.Signature.empty)
    unwrapped_return = _unwrap_annotated(return_annotation)
    if (
        metadata.render == "python"
        and return_annotation is not inspect.Signature.empty
        and unwrapped_return is not object
        and not _is_python_html_return_type(return_annotation)
    ):
        raise RouteValidationError(
            f"Route {metadata.method} {normalized_path!r} ({handler.__qualname__}) "
            f"uses render='python' and must return HTML, SafeHTML, or Response, "
            f"got {return_annotation!r}."
        )
    if (
        metadata.render == "template"
        and return_annotation is not inspect.Signature.empty
        and unwrapped_return is not object
        and not _is_template_return_type(return_annotation)
    ):
        raise RouteValidationError(
            f"Route {metadata.method} {normalized_path!r} ({handler.__qualname__}) "
            f"uses render='template' and must return Template or Response, "
            f"got {return_annotation!r}."
        )
    if (
        metadata.render == "react"
        and return_annotation is not inspect.Signature.empty
        and unwrapped_return is not object
        and not _is_react_return_type(return_annotation)
    ):
        raise RouteValidationError(
            f"Route {metadata.method} {normalized_path!r} ({handler.__qualname__}) "
            f"uses render='react' and must return React or Response, "
            f"got {return_annotation!r}."
        )
    if (
        metadata.render == "ssg"
        and return_annotation is not inspect.Signature.empty
        and unwrapped_return is not object
        and not _is_render_return_type(return_annotation)
    ):
        raise RouteValidationError(
            f"Route {metadata.method} {normalized_path!r} ({handler.__qualname__}) "
            f"uses render='ssg' and must return HTML, SafeHTML, Template, React, or Response, "
            f"got {return_annotation!r}."
        )

    is_render_return = _is_render_return_type(return_annotation)
    skip_json_return_validation = (
        return_annotation is inspect.Signature.empty
        or return_annotation is type(None)
        or is_render_return
        or metadata.render in HTML_RENDER_MODES
    )
    if not skip_json_return_validation:
        try:
            TypeAdapter(cast("type[object]", return_annotation))
        except Exception as exc:
            raise RouteValidationError(
                f"Invalid return type annotation {return_annotation!r} on route "
                f"{metadata.method} {normalized_path!r} ({handler.__qualname__}): {exc}"
            ) from exc

    resolved_include_in_schema = (
        metadata.include_in_schema
        if metadata.include_in_schema is not None
        else (parent_include_in_schema if parent_include_in_schema is not None else True)
    )
    resolved_responses = merge_responses(parent_responses, metadata.responses)
    for resp_spec in resolved_responses:
        if (
            resp_spec.model is not None
            and resp_spec.model is not type(None)
            and not _is_render_return_type(resp_spec.model)
        ):
            try:
                TypeAdapter(cast("type[object]", resp_spec.model))
            except Exception as exc:
                raise RouteValidationError(
                    f"Invalid response model {resp_spec.model!r} for status "
                    f"{resp_spec.status_code} on route {metadata.method} "
                    f"{normalized_path!r} ({handler.__qualname__}): {exc}"
                ) from exc

    merged_tags = tuple(dict.fromkeys((*extra_tags, *metadata.tags)))
    route_name = metadata.name or handler.__name__
    is_async = inspect.iscoroutinefunction(handler)

    route_cache_control = get_cache_control_metadata(handler)
    resolved_cache_control = (
        route_cache_control if route_cache_control is not None else parent_cache_control
    )
    merged_header_bytes: dict[str, bytes] = {}
    if parent_cache_control is not None:
        merged_header_bytes["cache-control"] = parent_cache_control.header_bytes
    for h_name, h_val in parent_response_headers:
        merged_header_bytes[h_name] = h_val.encode("latin-1")
    if route_cache_control is not None:
        merged_header_bytes["cache-control"] = route_cache_control.header_bytes
    for h_name, h_val in get_response_header_metadata(handler):
        merged_header_bytes[h_name] = h_val.encode("latin-1")
    resolved_response_headers = tuple(
        (h_name.encode("ascii"), h_val_bytes) for h_name, h_val_bytes in merged_header_bytes.items()
    )

    server_cache_meta = get_server_cache_metadata(handler)
    if server_cache_meta is not None:
        if server_cache_meta.condition is not None and not callable(server_cache_meta.condition):
            raise RouteValidationError(
                f"Invalid @Cache condition on route {metadata.method} {normalized_path!r}."
            )
        if (
            server_cache_meta.key is not None
            and not isinstance(server_cache_meta.key, str)
            and not callable(server_cache_meta.key)
        ):
            raise RouteValidationError(
                f"Invalid @Cache key on route {metadata.method} {normalized_path!r}."
            )

    tx_meta = get_transactional_metadata(handler)
    is_transactional = tx_meta is not None
    tx_session_param: str | None = None
    tx_session_source: Literal["handler", "controller"] | None = None
    if is_transactional:
        if not is_async:
            raise RouteValidationError(
                f"@Transactional on route {metadata.method} {normalized_path!r} "
                f"({handler.__qualname__}) requires an async def handler."
            )
        for d_spec in di_specs:
            if is_async_session_token(d_spec.annotation):
                tx_session_param = d_spec.name
                tx_session_source = "handler"
                break
        if tx_session_param is None:
            for c_spec in controller_di_params:
                if is_async_session_token(c_spec.annotation):
                    tx_session_param = c_spec.name
                    tx_session_source = "controller"
                    break
        if tx_session_param is None:
            raise RouteValidationError(
                f"@Transactional route {metadata.method} {normalized_path!r} "
                f"({handler.__qualname__}) requires an Inject[AsyncSession] dependency."
            )

    return RouteDefinition(
        method=metadata.method,
        path=metadata.path,
        normalized_path=normalized_path,
        structural_key=structural_path_key(normalized_path),
        handler=handler,
        handler_module=handler.__module__,
        handler_qualname=handler.__qualname__,
        is_async=is_async,
        status_code=metadata.status_code,
        name=route_name,
        tags=merged_tags,
        summary=metadata.summary,
        description=metadata.description,
        deprecated=metadata.deprecated,
        path_params=ordered_path_specs,
        query_params=tuple(query_specs),
        body_param=body_spec,
        return_annotation=return_annotation,
        di_params=tuple(di_specs),
        controller_di_params=controller_di_params,
        request_param=request_spec,
        header_params=tuple(header_specs),
        cookie_params=tuple(cookie_specs),
        form_param=form_spec,
        form_fields=tuple(form_field_specs),
        file_params=tuple(file_specs),
        controller_cls=controller_cls,
        router_module=router_module,
        router_name=router_name,
        router_entry_index=router_entry_index,
        source_file=_relative_source_file(handler),
        render_mode=metadata.render,
        static_paths=metadata.static_paths,
        version=resolved_version,
        include_in_schema=resolved_include_in_schema,
        responses=resolved_responses,
        auth=resolved_auth,
        is_public=resolved_is_public,
        middlewares=resolved_middlewares,
        cache_control=resolved_cache_control,
        response_headers=resolved_response_headers,
        server_cache=server_cache_meta,
        rate_limits=resolved_rate_limits,
        csrf_required=resolved_csrf,
        transactional=is_transactional,
        transactional_session_param=tx_session_param,
        transactional_session_source=tx_session_source,
    )


class RouteRegistry:
    """Validated, freezable registry of compiled route definitions."""

    def __init__(self) -> None:
        self._routes: list[RouteDefinition] = []
        self._seen_keys: set[tuple[str, str]] = set()
        self._frozen: bool = False
        self._sorted_routes: tuple[RouteDefinition, ...] = ()

    @property
    def is_frozen(self) -> bool:
        """Return True if the registry has been frozen."""
        return self._frozen

    @property
    def routes(self) -> tuple[RouteDefinition, ...]:
        """Return deterministically sorted registered routes."""
        if self._frozen:
            return self._sorted_routes
        return tuple(sorted(self._routes, key=lambda r: (r.normalized_path, r.method)))

    def register(self, route_def: RouteDefinition) -> None:
        """Add a validated RouteDefinition, raising DuplicateRouteError on conflict."""
        if self._frozen:
            raise RouteValidationError("Cannot register routes on a frozen RouteRegistry.")
        key = (route_def.method, route_def.structural_key)
        if key in self._seen_keys:
            raise DuplicateRouteError(
                f"Duplicate route detected: {route_def.method} {route_def.normalized_path!r} "
                f"(conflicts with existing structural route {route_def.structural_key!r})."
            )
        self._seen_keys.add(key)
        self._routes.append(route_def)

    def add_function(self, handler: Callable[..., object]) -> None:
        """Inspect and register all route decorators attached to *handler*."""
        metas = get_route_metadata(handler)
        if not metas:
            raise RouteValidationError(
                f"Function {handler.__qualname__!r} has no route metadata decorators."
            )
        for meta in metas:
            self.register(build_route_definition(handler, meta))

    def add_controller(self, controller_cls: type[object]) -> None:
        """Inspect and register all decorated route methods on a @Controller class."""
        ctrl_meta = get_controller_metadata(controller_cls)
        ctrl_ver_meta = get_version_metadata(controller_cls)
        if (
            ctrl_meta is not None
            and ctrl_meta.version is not None
            and ctrl_ver_meta is not None
            and ctrl_meta.version != ctrl_ver_meta.version
        ):
            raise RouteValidationError(
                f"Conflicting API versions on controller {controller_cls.__qualname__!r}: "
                f"{ctrl_meta.version!r} vs {ctrl_ver_meta.version!r}."
            )

        prefix = ctrl_meta.prefix if ctrl_meta is not None else ""
        tags = ctrl_meta.tags if ctrl_meta is not None else ()
        parent_version = (
            ctrl_meta.version
            if ctrl_meta is not None and ctrl_meta.version is not None
            else (ctrl_ver_meta.version if ctrl_ver_meta is not None else None)
        )
        parent_include = ctrl_meta.include_in_schema if ctrl_meta is not None else None
        parent_responses = ctrl_meta.responses if ctrl_meta is not None else ()

        ctrl_auth = get_auth_metadata(controller_cls)
        ctrl_public = is_public_target(controller_cls)
        if ctrl_auth is not None and ctrl_public:
            raise RouteValidationError(
                f"Controller {controller_cls.__qualname__!r} cannot be decorated with "
                "both @Authorize and @Public."
            )
        ctrl_middlewares = (
            *get_middleware_metadata(controller_cls),
            *(ctrl_meta.middlewares if ctrl_meta is not None else ()),
        )
        ctrl_cache_control = get_cache_control_metadata(controller_cls)
        ctrl_response_headers = get_response_header_metadata(controller_cls)
        ctrl_rate_limits = get_rate_limit_metadata(controller_cls)
        ctrl_csrf_meta = get_csrf_metadata(controller_cls)
        ctrl_csrf_exempt = is_csrf_exempt_target(controller_cls)
        if ctrl_csrf_meta is not None and ctrl_csrf_exempt:
            raise RouteValidationError(
                f"Controller {controller_cls.__qualname__!r} cannot be decorated with "
                "both @Csrf and @CsrfExempt."
            )
        ctrl_csrf: bool | None = (
            False if ctrl_csrf_exempt else (True if ctrl_csrf_meta is not None else None)
        )

        for attr_name in controller_cls.__dict__:
            raw_attr = controller_cls.__dict__[attr_name]
            if not callable(raw_attr):
                continue
            metas = get_route_metadata(raw_attr)
            for meta in metas:
                self.register(
                    build_route_definition(
                        raw_attr,
                        meta,
                        prefix=prefix,
                        extra_tags=tags,
                        controller_cls=controller_cls,
                        parent_version=parent_version,
                        parent_include_in_schema=parent_include,
                        parent_responses=parent_responses,
                        parent_auth=ctrl_auth,
                        parent_is_public=ctrl_public,
                        parent_middlewares=ctrl_middlewares,
                        parent_cache_control=ctrl_cache_control,
                        parent_response_headers=ctrl_response_headers,
                        parent_rate_limits=ctrl_rate_limits,
                        parent_csrf=ctrl_csrf,
                    )
                )

    def add_router(
        self,
        router: Router,
        *,
        router_module: str | None = None,
        router_name: str | None = None,
    ) -> None:
        """Register all routes collected inside a Router instance."""
        for idx, entry in enumerate(router.iter_entries()):
            self.register(
                build_route_definition(
                    entry.handler,
                    entry.metadata,
                    prefix=entry.prefix,
                    extra_tags=entry.tags,
                    router_module=router_module,
                    router_name=router_name,
                    router_entry_index=idx,
                    parent_version=entry.version,
                    parent_include_in_schema=entry.include_in_schema,
                    parent_responses=entry.responses,
                    parent_auth=entry.auth,
                    parent_is_public=entry.is_public,
                    parent_middlewares=entry.middlewares,
                    parent_rate_limits=entry.rate_limits,
                    parent_csrf=entry.csrf,
                )
            )

    def freeze(self) -> tuple[RouteDefinition, ...]:
        """Freeze the registry and return the deterministically sorted route tuple."""
        if not self._frozen:
            self._sorted_routes = tuple(
                sorted(self._routes, key=lambda r: (r.normalized_path, r.method))
            )
            self._frozen = True
        return self._sorted_routes

    def build_matcher[T](
        self,
        transform: Callable[[RouteDefinition], T],
    ) -> RouteMatcher[T]:
        """Construct a RouteMatcher mapping each registered route to *transform(route)*."""
        matcher: RouteMatcher[T] = RouteMatcher()
        for route_def in self.routes:
            matcher.add(route_def.method, route_def.normalized_path, transform(route_def))
        return matcher
