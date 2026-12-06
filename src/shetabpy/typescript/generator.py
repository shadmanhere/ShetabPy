"""TypeScript definition generator for Pydantic models, enums, and compiled routes."""

from __future__ import annotations

import inspect
import json
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum
from types import NoneType, UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin
from uuid import UUID

from pydantic import BaseModel

from shetabpy.core.metadata import HTML_RENDER_MODES, ParamSpec, RouteDefinition
from shetabpy.http.response import Response
from shetabpy.rendering.html import SafeHTML
from shetabpy.rendering.types import RenderResult
from shetabpy.routing.registry import RouteRegistry

_TS_STRING_TYPES: frozenset[type[object]] = frozenset(
    {str, UUID, datetime, date, time, Decimal, bytes}
)
_TS_NUMBER_TYPES: frozenset[type[object]] = frozenset({int, float})
_TS_ARRAY_ORIGINS: frozenset[object] = frozenset({list, set, frozenset, Sequence, Iterable})
_TS_MAP_ORIGINS: frozenset[object] = frozenset({dict, Mapping})


def _is_response_type(annotation: object) -> bool:
    if isinstance(annotation, type) and issubclass(annotation, (Response, SafeHTML, RenderResult)):
        return True
    origin = get_origin(annotation)
    if origin in (Union, UnionType):
        args = get_args(annotation)
        return bool(args) and all(_is_response_type(arg) for arg in args)
    return False


def _is_valid_ts_identifier(name: str) -> bool:
    return name.isidentifier() and not name.startswith(
        ("0", "1", "2", "3", "4", "5", "6", "7", "8", "9")
    )


def _format_ts_prop_name(name: str) -> str:
    return name if _is_valid_ts_identifier(name) else json.dumps(name)


def _literal_to_ts(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, Enum):
        return _literal_to_ts(value.value)
    return json.dumps(str(value))


def annotation_to_ts(annotation: object) -> str:
    """Convert a Python type annotation into its TypeScript type representation."""
    if annotation is inspect.Signature.empty or annotation is None or annotation is NoneType:
        return "null"
    if annotation is Any or annotation is object:
        return "unknown"

    origin = get_origin(annotation)
    if origin is Annotated:
        args = get_args(annotation)
        return annotation_to_ts(args[0]) if args else "unknown"

    if origin is Literal:
        args = get_args(annotation)
        if not args:
            return "never"
        literals = list(dict.fromkeys(_literal_to_ts(arg) for arg in args))
        return " | ".join(literals)

    if origin in (Union, UnionType):
        args = get_args(annotation)
        parts: list[str] = []
        has_null = False
        for arg in args:
            rendered = annotation_to_ts(arg)
            if rendered == "null":
                has_null = True
            elif rendered not in parts:
                parts.append(rendered)
        if has_null:
            parts.append("null")
        return " | ".join(parts) if parts else "unknown"

    if isinstance(annotation, type):
        if issubclass(annotation, (BaseModel, Enum)):
            return annotation.__name__
        if issubclass(annotation, bool):
            return "boolean"
        if annotation in _TS_NUMBER_TYPES:
            return "number"
        if annotation in _TS_STRING_TYPES:
            return "string"
        if annotation in (list, set, frozenset, tuple):
            return "unknown[]"
        if annotation is dict:
            return "Record<string, unknown>"
        if issubclass(annotation, (Response, SafeHTML, RenderResult)):
            return "string" if issubclass(annotation, SafeHTML) else "unknown"
        return "unknown"

    if origin in _TS_ARRAY_ORIGINS:
        args = get_args(annotation)
        inner = annotation_to_ts(args[0]) if args else "unknown"
        if " | " in inner:
            return f"({inner})[]"
        return f"{inner}[]"

    if origin is tuple:
        args = get_args(annotation)
        if len(args) == 2 and args[1] is Ellipsis:
            inner = annotation_to_ts(args[0])
            return f"({inner})[]" if " | " in inner else f"{inner}[]"
        if not args:
            return "unknown[]"
        return "[" + ", ".join(annotation_to_ts(arg) for arg in args) + "]"

    if origin in _TS_MAP_ORIGINS:
        args = get_args(annotation)
        if len(args) == 2:
            key_ts = annotation_to_ts(args[0])
            val_ts = annotation_to_ts(args[1])
            resolved_key = key_ts if key_ts in {"string", "number"} else "string"
            return f"Record<{resolved_key}, {val_ts}>"
        return "Record<string, unknown>"

    return "unknown"


def _collect_from_annotation(
    annotation: object,
    enums_seen: set[type[Enum]],
    models_seen: set[type[BaseModel]],
) -> None:
    if annotation is inspect.Signature.empty or annotation is None or annotation is NoneType:
        return

    origin = get_origin(annotation)
    if origin is Annotated:
        args = get_args(annotation)
        if args:
            _collect_from_annotation(args[0], enums_seen, models_seen)
        return

    if origin is not None:
        for arg in get_args(annotation):
            if arg is not Ellipsis:
                _collect_from_annotation(arg, enums_seen, models_seen)
        return

    if isinstance(annotation, type):
        if issubclass(annotation, Enum):
            enums_seen.add(annotation)
            return
        if issubclass(annotation, BaseModel):
            if annotation in models_seen:
                return
            models_seen.add(annotation)
            for field_info in annotation.model_fields.values():
                if field_info.annotation is not None:
                    _collect_from_annotation(field_info.annotation, enums_seen, models_seen)


def collect_models_and_enums(
    registry: RouteRegistry | None = None,
    *,
    models: Sequence[type[BaseModel]] = (),
    enums: Sequence[type[Enum]] = (),
) -> tuple[tuple[type[Enum], ...], tuple[type[BaseModel], ...]]:
    """Discover all referenced Enum and BaseModel types deterministically."""
    enums_seen: set[type[Enum]] = set(enums)
    models_seen: set[type[BaseModel]] = set()

    for model_cls in models:
        _collect_from_annotation(model_cls, enums_seen, models_seen)

    if registry is not None:
        for route_def in registry.freeze():
            if not route_def.include_in_schema:
                continue
            for param in (
                *route_def.path_params,
                *route_def.query_params,
                *route_def.header_params,
                *route_def.cookie_params,
            ):
                _collect_from_annotation(param.annotation, enums_seen, models_seen)
            if route_def.body_param is not None:
                _collect_from_annotation(
                    route_def.body_param.annotation,
                    enums_seen,
                    models_seen,
                )
            if route_def.form_param is not None:
                _collect_from_annotation(
                    route_def.form_param.annotation,
                    enums_seen,
                    models_seen,
                )
            for ff_spec in route_def.form_fields:
                _collect_from_annotation(ff_spec.annotation, enums_seen, models_seen)
            if route_def.return_annotation is not inspect.Signature.empty and not _is_response_type(
                route_def.return_annotation
            ):
                _collect_from_annotation(route_def.return_annotation, enums_seen, models_seen)
            for resp_spec in route_def.responses:
                if resp_spec.model is not None and not _is_response_type(resp_spec.model):
                    _collect_from_annotation(resp_spec.model, enums_seen, models_seen)

    sorted_enums = tuple(sorted(enums_seen, key=lambda cls: cls.__name__))
    sorted_models = tuple(sorted(models_seen, key=lambda cls: cls.__name__))
    return (sorted_enums, sorted_models)


def render_enum(enum_cls: type[Enum]) -> str:
    """Render a Python Enum class as a TypeScript export enum."""
    lines = [f"export enum {enum_cls.__name__} {{"]
    for member in enum_cls:
        val = member.value
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            rendered_val = str(val)
        else:
            rendered_val = json.dumps(str(val))
        lines.append(f"  {member.name} = {rendered_val},")
    lines.append("}")
    return "\n".join(lines)


def render_interface(model_cls: type[BaseModel]) -> str:
    """Render a Pydantic BaseModel class as a TypeScript export interface."""
    lines = [f"export interface {model_cls.__name__} {{"]
    for field_name, field_info in model_cls.model_fields.items():
        prop_name = field_info.alias or field_name
        ts_name = _format_ts_prop_name(prop_name)
        optional_mark = "?" if not field_info.is_required() else ""
        ts_type = (
            annotation_to_ts(field_info.annotation)
            if field_info.annotation is not None
            else "unknown"
        )
        lines.append(f"  {ts_name}{optional_mark}: {ts_type};")
    lines.append("}")
    return "\n".join(lines)


def _render_params_object(params: tuple[ParamSpec, ...]) -> str:
    if not params:
        return "Record<string, never>"
    fields: list[str] = []
    for p in params:
        opt = "?" if not p.required else ""
        ts_type = annotation_to_ts(p.annotation)
        wire_name = p.alias or p.name
        fields.append(f"{_format_ts_prop_name(wire_name)}{opt}: {ts_type}")
    return "{ " + "; ".join(fields) + " }"


def _render_route_response_ts(route_def: RouteDefinition) -> str:
    ret = route_def.return_annotation
    if ret is inspect.Signature.empty or ret is NoneType:
        return "void"
    return annotation_to_ts(ret)


def render_api_routes_interface(registry: RouteRegistry) -> str:
    """Render an export interface ApiRoutes mapping API route keys to typed contracts."""
    routes = [
        r
        for r in registry.freeze()
        if r.include_in_schema and r.render_mode not in HTML_RENDER_MODES
    ]
    lines = ["export interface ApiRoutes {"]
    for route_def in routes:
        route_key = json.dumps(f"{route_def.method} {route_def.normalized_path}")
        params_ts = _render_params_object(route_def.path_params)
        query_ts = _render_params_object(route_def.query_params)
        if route_def.body_param is not None:
            body_ts = annotation_to_ts(route_def.body_param.annotation)
        elif route_def.file_params:
            body_ts = "FormData"
        elif route_def.form_param is not None:
            body_ts = annotation_to_ts(route_def.form_param.annotation)
        elif route_def.form_fields:
            body_ts = _render_params_object(route_def.form_fields)
        else:
            body_ts = "never"
        resp_ts = _render_route_response_ts(route_def)
        lines.extend(
            [
                f"  {route_key}: {{",
                f"    method: {json.dumps(route_def.method)};",
                f"    path: {json.dumps(route_def.normalized_path)};",
                f"    params: {params_ts};",
                f"    query: {query_ts};",
                f"    body: {body_ts};",
                f"    response: {resp_ts};",
                "  };",
            ]
        )
    lines.append("}")
    return "\n".join(lines)


def render_typescript_definitions(
    registry: RouteRegistry | None = None,
    *,
    models: Sequence[type[BaseModel]] = (),
    enums: Sequence[type[Enum]] = (),
) -> str:
    """Render deterministic TypeScript definitions for models, enums, and routes."""
    sorted_enums, sorted_models = collect_models_and_enums(
        registry,
        models=models,
        enums=enums,
    )

    sections: list[str] = [
        "// Auto-generated by `shetabpy generate types`. Do not edit manually.",
    ]

    for enum_cls in sorted_enums:
        sections.append(render_enum(enum_cls))

    for model_cls in sorted_models:
        sections.append(render_interface(model_cls))

    if registry is not None:
        api_routes = [
            r
            for r in registry.freeze()
            if r.include_in_schema and r.render_mode not in HTML_RENDER_MODES
        ]
        if api_routes:
            sections.append(render_api_routes_interface(registry))

    return "\n\n".join(sections) + "\n"
