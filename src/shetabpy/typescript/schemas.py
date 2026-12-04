"""Static OpenAPI 3.1 JSON schema generation from compiled RouteRegistry metadata."""

from __future__ import annotations

import inspect
import json
from types import NoneType
from typing import cast

from pydantic import TypeAdapter

from shetabpy.core.metadata import ParamSpec, RouteDefinition
from shetabpy.http.response import Response
from shetabpy.routing.registry import RouteRegistry


def _is_response_type(annotation: object) -> bool:
    return isinstance(annotation, type) and issubclass(annotation, Response)


def _lift_defs(
    schema: dict[str, object],
    components_schemas: dict[str, dict[str, object]],
) -> dict[str, object]:
    cleaned = dict(schema)
    raw_defs = cleaned.pop("$defs", None)
    if isinstance(raw_defs, dict):
        defs_map = cast("dict[str, object]", raw_defs)
        for def_name in sorted(defs_map.keys()):
            def_body = defs_map[def_name]
            if isinstance(def_body, dict):
                components_schemas[def_name] = _lift_defs(
                    cast("dict[str, object]", def_body),
                    components_schemas,
                )
    return cleaned


def _schema_for_annotation(
    annotation: object,
    components_schemas: dict[str, dict[str, object]],
) -> dict[str, object]:
    adapter = TypeAdapter(cast("type[object]", annotation))
    raw_schema = cast(
        "dict[str, object]",
        adapter.json_schema(ref_template="#/components/schemas/{model}"),
    )
    return _lift_defs(raw_schema, components_schemas)


def _param_entry(
    param: ParamSpec,
    location: str,
    components_schemas: dict[str, dict[str, object]],
) -> dict[str, object]:
    param_name = param.alias or param.name
    return {
        "name": param_name,
        "in": location,
        "required": True if location == "path" else param.required,
        "schema": _schema_for_annotation(param.annotation, components_schemas),
    }


def _unique_operation_id(route_def: RouteDefinition, seen_ids: set[str]) -> str:
    base = route_def.name
    if base not in seen_ids:
        seen_ids.add(base)
        return base
    fallback = f"{route_def.method.lower()}_{base}"
    idx = 2
    candidate = fallback
    while candidate in seen_ids:
        candidate = f"{fallback}_{idx}"
        idx += 1
    seen_ids.add(candidate)
    return candidate


def generate_openapi_schema(
    registry: RouteRegistry,
    *,
    title: str = "ShetabPy API",
    version: str = "0.1.0",
) -> dict[str, object]:
    """Generate a deterministic OpenAPI 3.1.0 specification dictionary."""
    routes = registry.freeze()
    paths: dict[str, dict[str, object]] = {}
    components_schemas: dict[str, dict[str, object]] = {}
    seen_op_ids: set[str] = set()

    for route_def in routes:
        parameters: list[dict[str, object]] = []
        for p_spec in route_def.path_params:
            parameters.append(_param_entry(p_spec, "path", components_schemas))
        for q_spec in route_def.query_params:
            parameters.append(_param_entry(q_spec, "query", components_schemas))
        for h_spec in route_def.header_params:
            parameters.append(_param_entry(h_spec, "header", components_schemas))
        for c_spec in route_def.cookie_params:
            parameters.append(_param_entry(c_spec, "cookie", components_schemas))

        operation: dict[str, object] = {
            "operationId": _unique_operation_id(route_def, seen_op_ids),
        }
        if route_def.tags:
            operation["tags"] = list(route_def.tags)
        if route_def.summary is not None:
            operation["summary"] = route_def.summary
        if route_def.description is not None:
            operation["description"] = route_def.description
        if route_def.deprecated:
            operation["deprecated"] = True
        if parameters:
            operation["parameters"] = parameters

        if route_def.body_param is not None:
            body_schema = _schema_for_annotation(
                route_def.body_param.annotation,
                components_schemas,
            )
            operation["requestBody"] = {
                "required": route_def.body_param.required,
                "content": {
                    "application/json": {"schema": body_schema},
                },
            }
        elif route_def.form_param is not None:
            form_schema = _schema_for_annotation(
                route_def.form_param.annotation,
                components_schemas,
            )
            operation["requestBody"] = {
                "required": route_def.form_param.required,
                "content": {
                    "application/x-www-form-urlencoded": {"schema": form_schema},
                },
            }

        responses: dict[str, object] = {}
        status_key = str(route_def.status_code)
        if (
            route_def.return_annotation is inspect.Signature.empty
            or route_def.return_annotation is NoneType
        ):
            responses[status_key] = {"description": "Successful Response"}
        elif _is_response_type(route_def.return_annotation):
            resp_cls = cast("type[Response]", route_def.return_annotation)
            responses[status_key] = {"description": f"{resp_cls.__name__} Response"}
        else:
            resp_schema = _schema_for_annotation(
                route_def.return_annotation,
                components_schemas,
            )
            responses[status_key] = {
                "description": "Successful Response",
                "content": {
                    "application/json": {"schema": resp_schema},
                },
            }

        has_validation_inputs = bool(
            parameters or route_def.body_param is not None or route_def.form_param is not None
        )
        if has_validation_inputs and status_key != "422":
            responses["422"] = {"description": "Validation Error"}

        operation["responses"] = responses

        path_item = paths.setdefault(route_def.normalized_path, {})
        path_item[route_def.method.lower()] = operation

    document: dict[str, object] = {
        "openapi": "3.1.0",
        "info": {
            "title": title,
            "version": version,
        },
        "paths": paths,
    }
    if components_schemas:
        document["components"] = {
            "schemas": {
                name: components_schemas[name] for name in sorted(components_schemas.keys())
            }
        }
    return document


def render_openapi_json(
    registry: RouteRegistry,
    *,
    title: str = "ShetabPy API",
    version: str = "0.1.0",
) -> str:
    """Render deterministic pretty-printed OpenAPI 3.1.0 JSON."""
    schema = generate_openapi_schema(registry, title=title, version=version)
    return json.dumps(schema, indent=2) + "\n"
