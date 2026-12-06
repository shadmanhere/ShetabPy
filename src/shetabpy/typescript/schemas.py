"""Static OpenAPI 3.1 JSON schema generation from compiled RouteRegistry metadata."""

from __future__ import annotations

import inspect
import json
from http import HTTPStatus
from types import NoneType, UnionType
from typing import Annotated, Union, cast, get_args, get_origin

from pydantic import BaseModel, TypeAdapter

from shetabpy.core.metadata import (
    HTML_RENDER_MODES,
    AuthMetadata,
    ParamSpec,
    RouteDefinition,
)
from shetabpy.exceptions import ErrorResponse
from shetabpy.http.response import HTMLResponse, Response
from shetabpy.rendering.html import SafeHTML
from shetabpy.rendering.types import RenderResult
from shetabpy.routing.registry import RouteRegistry


def _unwrap_annotated(annotation: object) -> object:
    current = annotation
    while get_origin(current) is Annotated:
        args = get_args(current)
        if not args:
            break
        current = args[0]
    return current


def _is_response_type(annotation: object) -> bool:
    unwrapped = _unwrap_annotated(annotation)
    if isinstance(unwrapped, type) and issubclass(unwrapped, Response):
        return True
    origin = get_origin(unwrapped)
    if origin in (Union, UnionType):
        args = get_args(unwrapped)
        return bool(args) and all(_is_response_type(arg) for arg in args)
    return False


def _is_html_return(annotation: object) -> bool:
    unwrapped = _unwrap_annotated(annotation)
    if isinstance(unwrapped, type) and issubclass(unwrapped, (HTMLResponse, SafeHTML)):
        return True
    origin = get_origin(unwrapped)
    if origin in (Union, UnionType):
        args = get_args(unwrapped)
        return bool(args) and any(_is_html_return(arg) for arg in args)
    return False


def _is_render_type(annotation: object) -> bool:
    unwrapped = _unwrap_annotated(annotation)
    if isinstance(unwrapped, type) and issubclass(unwrapped, (Response, SafeHTML, RenderResult)):
        return True
    origin = get_origin(unwrapped)
    if origin in (Union, UnionType):
        args = get_args(unwrapped)
        return bool(args) and all(_is_render_type(arg) for arg in args)
    return False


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


def _security_scheme_for_auth(
    auth: AuthMetadata,
) -> tuple[str, dict[str, object]]:
    scheme_token = auth.www_authenticate.split()[0].lower() if auth.www_authenticate else "bearer"
    if scheme_token == "bearer":
        return ("bearerAuth", {"type": "http", "scheme": "bearer"})
    if scheme_token == "basic":
        return ("basicAuth", {"type": "http", "scheme": "basic"})
    slug = "".join(ch if ch.isalnum() else "_" for ch in scheme_token).strip("_") or "custom"
    return (f"{slug}Auth", {"type": "http", "scheme": scheme_token})


def generate_openapi_schema(
    registry: RouteRegistry,
    *,
    title: str = "ShetabPy API",
    version: str = "0.1.0",
    require_auth_by_default: bool = False,
) -> dict[str, object]:
    """Generate a deterministic OpenAPI 3.1.0 specification dictionary."""
    routes = registry.freeze()
    paths: dict[str, dict[str, object]] = {}
    components_schemas: dict[str, dict[str, object]] = {}
    security_schemes: dict[str, dict[str, object]] = {}
    seen_op_ids: set[str] = set()
    needs_error_schema = False

    for route_def in routes:
        if not route_def.include_in_schema:
            continue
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
        elif route_def.file_params or route_def.form_fields:
            req_properties: dict[str, object] = {}
            req_required: list[str] = []
            if route_def.form_param is not None:
                base_form_schema = _schema_for_annotation(
                    route_def.form_param.annotation,
                    components_schemas,
                )
                if "$ref" in base_form_schema and isinstance(base_form_schema["$ref"], str):
                    ref_name = base_form_schema["$ref"].rsplit("/", 1)[-1]
                    base_form_schema = components_schemas.get(ref_name, {})
                raw_props = base_form_schema.get("properties")
                if isinstance(raw_props, dict):
                    for k, v in cast("dict[str, object]", raw_props).items():
                        req_properties[k] = v
                raw_req = base_form_schema.get("required")
                if isinstance(raw_req, list) and route_def.form_param.required:
                    for item in cast("list[object]", raw_req):
                        if isinstance(item, str) and item not in req_required:
                            req_required.append(item)

            for ff_spec in route_def.form_fields:
                ff_key = ff_spec.alias or ff_spec.name
                req_properties[ff_key] = _schema_for_annotation(
                    ff_spec.annotation,
                    components_schemas,
                )
                if ff_spec.required and ff_key not in req_required:
                    req_required.append(ff_key)

            for f_spec in route_def.file_params:
                f_key = f_spec.alias or f_spec.name
                if f_spec.is_multi:
                    req_properties[f_key] = {
                        "type": "array",
                        "items": {"type": "string", "format": "binary"},
                    }
                else:
                    req_properties[f_key] = {"type": "string", "format": "binary"}
                if f_spec.required and f_key not in req_required:
                    req_required.append(f_key)

            body_obj_schema: dict[str, object] = {
                "type": "object",
                "properties": req_properties,
            }
            if req_required:
                body_obj_schema["required"] = req_required
            media_type = (
                "multipart/form-data"
                if route_def.file_params
                else "application/x-www-form-urlencoded"
            )
            any_required = (
                any(f.required for f in route_def.file_params)
                or any(ff.required for ff in route_def.form_fields)
                or (route_def.form_param is not None and route_def.form_param.required)
            )
            operation["requestBody"] = {
                "required": any_required,
                "content": {
                    media_type: {"schema": body_obj_schema},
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
        if route_def.render_mode in HTML_RENDER_MODES or _is_html_return(
            route_def.return_annotation
        ):
            responses[status_key] = {
                "description": "HTML Response",
                "content": {
                    "text/html": {"schema": {"type": "string"}},
                },
            }
        elif (
            route_def.return_annotation is inspect.Signature.empty
            or route_def.return_annotation is NoneType
        ):
            responses[status_key] = {"description": "Successful Response"}
        elif _is_response_type(route_def.return_annotation):
            unwrapped_ret = _unwrap_annotated(route_def.return_annotation)
            desc = (
                f"{unwrapped_ret.__name__} Response"
                if isinstance(unwrapped_ret, type)
                else "HTTP Response"
            )
            responses[status_key] = {"description": desc}
        elif _is_render_type(route_def.return_annotation):
            responses[status_key] = {"description": "Rendered Response"}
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
            parameters
            or route_def.body_param is not None
            or route_def.form_param is not None
            or route_def.form_fields
            or route_def.file_params
        )
        if has_validation_inputs and status_key != "422":
            needs_error_schema = True
            responses["422"] = {
                "description": "Validation Error",
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/ErrorResponse"},
                    },
                },
            }
        if (route_def.body_param is not None or route_def.file_params) and status_key != "400":
            needs_error_schema = True
            responses["400"] = {
                "description": "Bad Request",
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/ErrorResponse"},
                    },
                },
            }

        effective_auth = (
            route_def.auth
            if route_def.auth is not None
            else (AuthMetadata() if require_auth_by_default and not route_def.is_public else None)
        )
        if effective_auth is not None:
            scheme_name, scheme_def = _security_scheme_for_auth(effective_auth)
            security_schemes.setdefault(scheme_name, scheme_def)
            operation["security"] = [{scheme_name: list(effective_auth.scopes)}]
            if status_key != "401" and "401" not in responses:
                needs_error_schema = True
                responses["401"] = {
                    "description": "Unauthorized",
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/ErrorResponse"},
                        },
                    },
                }
            if effective_auth.scopes and status_key != "403" and "403" not in responses:
                needs_error_schema = True
                responses["403"] = {
                    "description": "Forbidden",
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/ErrorResponse"},
                        },
                    },
                }

        for resp_spec in route_def.responses:
            spec_key = str(resp_spec.status_code)
            if resp_spec.description is not None:
                spec_desc = resp_spec.description
            else:
                try:
                    spec_desc = HTTPStatus(resp_spec.status_code).phrase
                except ValueError:
                    spec_desc = "Response"

            if resp_spec.model is None or resp_spec.model is NoneType:
                responses[spec_key] = {"description": spec_desc}
            elif _is_html_return(resp_spec.model) or resp_spec.media_type == "text/html":
                responses[spec_key] = {
                    "description": spec_desc,
                    "content": {
                        "text/html": {"schema": {"type": "string"}},
                    },
                }
            elif _is_response_type(resp_spec.model):
                responses[spec_key] = {"description": spec_desc}
            else:
                unwrapped_model = _unwrap_annotated(resp_spec.model)
                if isinstance(unwrapped_model, type) and issubclass(unwrapped_model, BaseModel):
                    components_schemas[unwrapped_model.__name__] = _schema_for_annotation(
                        unwrapped_model,
                        components_schemas,
                    )
                    spec_schema: dict[str, object] = {
                        "$ref": f"#/components/schemas/{unwrapped_model.__name__}",
                    }
                else:
                    spec_schema = _schema_for_annotation(
                        resp_spec.model,
                        components_schemas,
                    )
                responses[spec_key] = {
                    "description": spec_desc,
                    "content": {
                        resp_spec.media_type: {"schema": spec_schema},
                    },
                }

        operation["responses"] = responses

        path_item = paths.setdefault(route_def.normalized_path, {})
        path_item[route_def.method.lower()] = operation

    if needs_error_schema:
        components_schemas["ErrorResponse"] = _schema_for_annotation(
            ErrorResponse,
            components_schemas,
        )

    document: dict[str, object] = {
        "openapi": "3.1.0",
        "info": {
            "title": title,
            "version": version,
        },
        "paths": paths,
    }
    if components_schemas or security_schemes:
        components_obj: dict[str, object] = {}
        if components_schemas:
            components_obj["schemas"] = {
                name: components_schemas[name] for name in sorted(components_schemas.keys())
            }
        if security_schemes:
            components_obj["securitySchemes"] = {
                name: security_schemes[name] for name in sorted(security_schemes.keys())
            }
        document["components"] = components_obj
    return document


def render_openapi_json(
    registry: RouteRegistry,
    *,
    title: str = "ShetabPy API",
    version: str = "0.1.0",
    require_auth_by_default: bool = False,
) -> str:
    """Render deterministic pretty-printed OpenAPI 3.1.0 JSON."""
    schema = generate_openapi_schema(
        registry,
        title=title,
        version=version,
        require_auth_by_default=require_auth_by_default,
    )
    return json.dumps(schema, indent=2) + "\n"
