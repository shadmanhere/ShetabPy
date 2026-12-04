"""AOT route compiler: in-memory dispatch compilation and Python codegen."""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import NoneType, UnionType
from typing import Union, cast, get_args, get_origin
from urllib.parse import parse_qs
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from shetabpy.core.asgi import HTTPHandler, HTTPScope, Receive, Send, send_json_bytes
from shetabpy.core.discovery import discover_from_modules
from shetabpy.core.metadata import ParamSpec, RouteDefinition
from shetabpy.exceptions import CompilationError, HTTPException
from shetabpy.routing.matching import RouteMatcher
from shetabpy.routing.registry import RouteRegistry
from shetabpy.routing.router import Router

_TRUE_VALUES: frozenset[str] = frozenset({"1", "true", "t", "yes", "y", "on"})
_FALSE_VALUES: frozenset[str] = frozenset({"0", "false", "f", "no", "n", "off"})

_CompiledDispatchFn = Callable[[HTTPScope, Receive, Send, dict[str, str]], Awaitable[None]]


def coerce_bool(raw: str, param_name: str) -> bool:
    """Parse a boolean query or path string strictly."""
    normalized = raw.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise HTTPException(
        422,
        f"Invalid boolean value {raw!r} for parameter {param_name!r}.",
        error_code="validation_error",
    )


def coerce_scalar(raw: str, target_type: object, param_name: str) -> object:
    """Coerce a raw string parameter into its target scalar type."""
    if target_type is str:
        return raw
    if target_type is bool:
        return coerce_bool(raw, param_name)
    if target_type is int:
        try:
            return int(raw)
        except ValueError as exc:
            raise HTTPException(
                422,
                f"Invalid integer value {raw!r} for parameter {param_name!r}.",
                error_code="validation_error",
            ) from exc
    if target_type is float:
        try:
            return float(raw)
        except ValueError as exc:
            raise HTTPException(
                422,
                f"Invalid float value {raw!r} for parameter {param_name!r}.",
                error_code="validation_error",
            ) from exc
    if target_type is UUID:
        try:
            return UUID(raw)
        except ValueError as exc:
            raise HTTPException(
                422,
                f"Invalid UUID value {raw!r} for parameter {param_name!r}.",
                error_code="validation_error",
            ) from exc
    raise HTTPException(
        422,
        f"Unsupported parameter type for {param_name!r}.",
        error_code="validation_error",
    )


def parse_query_params(scope: HTTPScope) -> dict[str, list[str]]:
    """Decode ASGI query_string bytes into a multi-value mapping."""
    raw_qs = scope.get("query_string", b"")
    if not raw_qs:
        return {}
    return parse_qs(raw_qs.decode("latin-1"), keep_blank_values=True)


async def read_request_body(receive: Receive, *, max_bytes: int = 1_048_576) -> bytes:
    """Read an ASGI HTTP request body while enforcing *max_bytes*."""
    chunks: list[bytes] = []
    total = 0
    while True:
        event = await receive()
        event_type = event.get("type")
        if event_type == "http.disconnect":
            break
        if event_type != "http.request":
            continue
        raw_chunk = event.get("body", b"")
        chunk = raw_chunk if isinstance(raw_chunk, bytes) else b""
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                413,
                "Request body exceeds maximum allowed size.",
                error_code="payload_too_large",
            )
        if chunk:
            chunks.append(chunk)
        if not event.get("more_body", False):
            break
    return b"".join(chunks)


def build_registry(
    *,
    scan: Sequence[str] = (),
    functions: Sequence[Callable[..., object]] = (),
    controllers: Sequence[type[object]] = (),
    routers: Sequence[Router] = (),
) -> RouteRegistry:
    """Discover, validate, and freeze a RouteRegistry from all provided inputs."""
    registry = RouteRegistry()
    discovered = discover_from_modules(scan) if scan else None

    all_functions: list[Callable[..., object]] = list(functions)
    all_controllers: list[type[object]] = list(controllers)
    all_routers: list[Router] = list(routers)

    if discovered is not None:
        all_functions.extend(discovered.functions)
        all_controllers.extend(discovered.controllers)
        all_routers.extend(discovered.routers)

    for func in all_functions:
        registry.add_function(func)
    for controller_cls in all_controllers:
        registry.add_controller(controller_cls)
    for router in all_routers:
        registry.add_router(router)

    registry.freeze()
    return registry


@dataclass(frozen=True, slots=True)
class CompiledApplication:
    """In-memory compiled route registry, matcher, and ASGI HTTP handler."""

    registry: RouteRegistry
    matcher: RouteMatcher[_CompiledDispatchFn]
    http_handler: HTTPHandler


def _build_specialized_route_handler(
    route_def: RouteDefinition,
    *,
    max_body_bytes: int,
) -> _CompiledDispatchFn:
    controller_instance = route_def.controller_cls() if route_def.controller_cls else None
    raw_callable: Callable[..., object] = (
        getattr(controller_instance, route_def.handler.__name__)
        if controller_instance is not None
        else route_def.handler
    )

    body_adapter: TypeAdapter[object] | None = (
        TypeAdapter(cast("type[object]", route_def.body_param.annotation))
        if route_def.body_param is not None
        else None
    )
    response_adapter: TypeAdapter[object] | None = (
        TypeAdapter(cast("type[object]", route_def.return_annotation))
        if route_def.return_annotation is not inspect.Signature.empty
        and route_def.return_annotation is not NoneType
        else None
    )
    fallback_adapter: TypeAdapter[object] = TypeAdapter(object)
    path_params_spec = route_def.path_params
    query_params_spec = route_def.query_params
    body_param_spec = route_def.body_param
    status_code = route_def.status_code
    is_async = route_def.is_async

    async def _dispatch(
        scope: HTTPScope,
        receive: Receive,
        send: Send,
        path_params: dict[str, str],
    ) -> None:
        kwargs: dict[str, object] = {}

        for p_spec in path_params_spec:
            raw_val = path_params[p_spec.name]
            kwargs[p_spec.name] = coerce_scalar(raw_val, p_spec.annotation, p_spec.name)

        if query_params_spec:
            query_map = parse_query_params(scope)
            for q_spec in query_params_spec:
                values = query_map.get(q_spec.name)
                if not values:
                    if q_spec.required:
                        raise HTTPException(
                            422,
                            f"Missing required query parameter {q_spec.name!r}.",
                            error_code="validation_error",
                        )
                    kwargs[q_spec.name] = q_spec.default if q_spec.has_default else None
                else:
                    kwargs[q_spec.name] = coerce_scalar(values[-1], q_spec.annotation, q_spec.name)

        if body_param_spec is not None and body_adapter is not None:
            raw_body = await read_request_body(receive, max_bytes=max_body_bytes)
            if not raw_body:
                if body_param_spec.required:
                    raise HTTPException(
                        422,
                        f"Missing required request body for parameter {body_param_spec.name!r}.",
                        error_code="validation_error",
                    )
                kwargs[body_param_spec.name] = (
                    body_param_spec.default if body_param_spec.has_default else None
                )
            else:
                try:
                    kwargs[body_param_spec.name] = body_adapter.validate_json(raw_body)
                except ValidationError as exc:
                    raise HTTPException(
                        422,
                        f"Request validation failed: {exc.errors()[0]['msg']}",
                        error_code="validation_error",
                    ) from exc

        if is_async:
            result = await cast("Awaitable[object]", raw_callable(**kwargs))
        else:
            result = await asyncio.to_thread(raw_callable, **kwargs)

        adapter = response_adapter if response_adapter is not None else fallback_adapter
        encoded = adapter.dump_json(result)
        await send_json_bytes(send, status_code, encoded)

    return _dispatch


def compile_registry(
    registry: RouteRegistry,
    *,
    max_body_bytes: int = 1_048_576,
) -> CompiledApplication:
    """Compile a frozen RouteRegistry into an O(1)+trie ASGI HTTPHandler."""
    registry.freeze()
    matcher = registry.build_matcher(
        lambda route_def: _build_specialized_route_handler(
            route_def,
            max_body_bytes=max_body_bytes,
        )
    )

    async def http_handler(scope: HTTPScope, receive: Receive, send: Send) -> None:
        match = matcher.match(scope["method"], scope["path"])
        if match.status == "matched" and match.target is not None:
            await match.target(scope, receive, send, match.path_params)
            return
        if match.status == "method_not_allowed":
            allow_header = ", ".join(match.allowed_methods)
            raise HTTPException(
                405,
                f"Method {scope['method']} not allowed for {scope['path']!r}.",
                headers={"Allow": allow_header},
                error_code="method_not_allowed",
            )
        raise HTTPException(404, "Not Found", error_code="not_found")

    return CompiledApplication(registry=registry, matcher=matcher, http_handler=http_handler)


class _ImportTracker:
    """Tracks deterministic module symbol imports for generated Python artifacts."""

    def __init__(self) -> None:
        self._aliases: dict[tuple[str, str], str] = {}
        self._counter: int = 0

    def add(self, module_name: str, qualname: str) -> str:
        if "." in qualname and "<locals>" in qualname:
            raise CompilationError(
                f"Cannot AOT-emit local symbol {qualname!r} from {module_name!r}; "
                "route handlers and models must be defined at module scope."
            )
        key = (module_name, qualname)
        existing = self._aliases.get(key)
        if existing is not None:
            return existing
        alias = f"_sym_{self._counter}"
        self._counter += 1
        self._aliases[key] = alias
        return alias

    def render_imports(self) -> list[str]:
        lines: list[str] = []
        for (mod_name, qualname), alias in sorted(self._aliases.items()):
            top_name = qualname.split(".")[0]
            lines.append(f"from {mod_name} import {top_name} as {alias}")
        return lines


_BUILTIN_TYPE_NAMES: dict[type[object], str] = {
    str: "str",
    int: "int",
    float: "float",
    bool: "bool",
    bytes: "bytes",
    dict: "dict",
    list: "list",
    tuple: "tuple",
    set: "set",
    frozenset: "frozenset",
    object: "object",
}


def _render_type_expr(annotation: object, imports: _ImportTracker) -> str:
    if annotation is None or annotation is NoneType:
        return "None"
    if isinstance(annotation, type):
        builtin_name = _BUILTIN_TYPE_NAMES.get(annotation)
        if builtin_name is not None:
            return builtin_name
        if annotation.__module__ == "builtins":
            return annotation.__name__
        return imports.add(annotation.__module__, annotation.__name__)

    origin = get_origin(annotation)
    if origin in (Union, UnionType):
        args = get_args(annotation)
        return " | ".join(_render_type_expr(arg, imports) for arg in args)

    if origin is not None:
        origin_expr = _render_type_expr(origin, imports)
        args = get_args(annotation)
        if not args:
            return origin_expr
        rendered_args = ", ".join(
            "..." if arg is Ellipsis else _render_type_expr(arg, imports) for arg in args
        )
        return f"{origin_expr}[{rendered_args}]"

    raise CompilationError(
        f"Cannot emit AOT type expression for unsupported annotation {annotation!r}."
    )


def _scalar_coercer_expr(param: ParamSpec, raw_expr: str) -> str:
    target = param.annotation
    if target is str:
        return raw_expr
    if target is bool:
        return f"coerce_bool({raw_expr}, {param.name!r})"
    if target is int:
        return f"coerce_int({raw_expr}, {param.name!r})"
    if target is float:
        return f"coerce_float({raw_expr}, {param.name!r})"
    if target is UUID:
        return f"coerce_uuid({raw_expr}, {param.name!r})"
    raise CompilationError(f"Unsupported scalar type {target!r} for {param.name!r}.")


@dataclass(frozen=True, slots=True)
class BuildArtifactResult:
    """Summary of generated AOT build artifacts (always using relative output paths)."""

    compiled_app_path: Path
    manifest_path: Path
    route_count: int


def render_compiled_app_source(
    registry: RouteRegistry,
    *,
    max_body_bytes: int = 1_048_576,
) -> str:
    """Generate deterministic Python source code for pre-wired AOT request dispatch."""
    routes = registry.freeze()
    imports = _ImportTracker()
    lines: list[str] = [
        '"""Auto-generated by `shetabpy build`. Do not edit manually."""',
        "",
        "from __future__ import annotations",
        "",
        "import asyncio",
        "from collections.abc import Awaitable",
        "from typing import cast",
        "",
        "from pydantic import TypeAdapter, ValidationError",
        "",
        "from shetabpy.application import Shetab",
        "from shetabpy.config import ShetabConfig",
        "from shetabpy.core.asgi import HTTPScope, Receive, Send, send_json_bytes",
        "from shetabpy.core.compiler import (",
        "    coerce_bool,",
        "    coerce_float,",
        "    coerce_int,",
        "    coerce_uuid,",
        "    parse_query_params,",
        "    read_request_body,",
        ")",
        "from shetabpy.exceptions import HTTPException",
        "from shetabpy.routing.matching import RouteMatcher",
        "",
    ]

    adapter_lines: list[str] = []
    controller_lines: list[str] = []
    handler_lines: list[str] = []
    matcher_lines: list[str] = ["_MATCHER: RouteMatcher[object] = RouteMatcher()"]

    controller_aliases: dict[type[object], str] = {}

    for idx, route_def in enumerate(routes):
        handler_alias = (
            imports.add(route_def.controller_cls.__module__, route_def.controller_cls.__name__)
            if route_def.controller_cls is not None
            else imports.add(route_def.handler_module, route_def.handler.__name__)
        )

        call_target = handler_alias
        if route_def.controller_cls is not None:
            ctrl_alias = controller_aliases.get(route_def.controller_cls)
            if ctrl_alias is None:
                ctrl_alias = f"_ctrl_{len(controller_aliases)}"
                controller_aliases[route_def.controller_cls] = ctrl_alias
                controller_lines.append(f"{ctrl_alias} = {handler_alias}()")
            call_target = f"{ctrl_alias}.{route_def.handler.__name__}"

        body_adapter_name: str | None = None
        if route_def.body_param is not None:
            body_adapter_name = f"_BODY_ADAPTER_{idx}"
            body_type_expr = _render_type_expr(route_def.body_param.annotation, imports)
            adapter_lines.append(
                f"{body_adapter_name}: TypeAdapter[{body_type_expr}] = "
                f"TypeAdapter({body_type_expr})"
            )

        resp_adapter_name = f"_RESP_ADAPTER_{idx}"
        if (
            route_def.return_annotation is not inspect.Signature.empty
            and route_def.return_annotation is not NoneType
        ):
            resp_type_expr = _render_type_expr(route_def.return_annotation, imports)
            adapter_lines.append(
                f"{resp_adapter_name}: TypeAdapter[{resp_type_expr}] = "
                f"TypeAdapter({resp_type_expr})"
            )
        else:
            adapter_lines.append(f"{resp_adapter_name}: TypeAdapter[object] = TypeAdapter(object)")

        fn_name = f"_route_{idx}"
        handler_lines.extend(
            [
                f"async def {fn_name}(",
                "    scope: HTTPScope,",
                "    receive: Receive,",
                "    send: Send,",
                "    path_params: dict[str, str],",
                ") -> None:",
            ]
        )

        call_args: list[str] = []
        for p_spec in route_def.path_params:
            expr = _scalar_coercer_expr(p_spec, f"path_params[{p_spec.name!r}]")
            var_name = f"_p_{p_spec.name}"
            handler_lines.append(f"    {var_name} = {expr}")
            call_args.append(f"{p_spec.name}={var_name}")

        if route_def.query_params:
            handler_lines.append("    _query = parse_query_params(scope)")
            for q_spec in route_def.query_params:
                q_vals = f"_qvals_{q_spec.name}"
                q_var = f"_q_{q_spec.name}"
                handler_lines.append(f"    {q_vals} = _query.get({q_spec.name!r})")
                handler_lines.append(f"    if not {q_vals}:")
                if q_spec.required:
                    msg = repr(f"Missing required query parameter {q_spec.name!r}.")
                    handler_lines.append(
                        f"        raise HTTPException(422, {msg}, error_code='validation_error')"
                    )
                else:
                    default_expr = repr(q_spec.default) if q_spec.has_default else "None"
                    handler_lines.append(f"        {q_var} = {default_expr}")
                handler_lines.append("    else:")
                coerced_q = _scalar_coercer_expr(q_spec, f"{q_vals}[-1]")
                handler_lines.append(f"        {q_var} = {coerced_q}")
                call_args.append(f"{q_spec.name}={q_var}")

        if route_def.body_param is not None and body_adapter_name is not None:
            b_spec = route_def.body_param
            handler_lines.append(
                f"    _raw_body = await read_request_body(receive, max_bytes={max_body_bytes})"
            )
            handler_lines.append("    if not _raw_body:")
            if b_spec.required:
                msg = repr(f"Missing required request body for parameter {b_spec.name!r}.")
                handler_lines.append(
                    f"        raise HTTPException(422, {msg}, error_code='validation_error')"
                )
            else:
                b_default = repr(b_spec.default) if b_spec.has_default else "None"
                handler_lines.append(f"        _body = {b_default}")
            handler_lines.extend(
                [
                    "    else:",
                    "        try:",
                    f"            _body = {body_adapter_name}.validate_json(_raw_body)",
                    "        except ValidationError as exc:",
                    "            raise HTTPException(",
                    "                422,",
                    "                f\"Request validation failed: {exc.errors()[0]['msg']}\",",
                    '                error_code="validation_error",',
                    "            ) from exc",
                ]
            )
            call_args.append(f"{b_spec.name}=_body")

        joined_args = ", ".join(call_args)
        if route_def.is_async:
            handler_lines.append(
                f"    _result = await cast('Awaitable[object]', {call_target}({joined_args}))"
            )
        else:
            handler_lines.append(
                f"    _result = await asyncio.to_thread({call_target}"
                + (f", {joined_args}" if joined_args else "")
                + ")"
            )
        handler_lines.extend(
            [
                f"    _encoded = {resp_adapter_name}.dump_json(_result)",
                f"    await send_json_bytes(send, {route_def.status_code}, _encoded)",
                "",
            ]
        )

        matcher_lines.append(
            f"_MATCHER.add({route_def.method!r}, {route_def.normalized_path!r}, {fn_name})"
        )

    lines.extend(imports.render_imports())
    lines.append("")
    lines.extend(adapter_lines)
    lines.append("")
    if controller_lines:
        lines.extend(controller_lines)
        lines.append("")
    lines.extend(handler_lines)
    lines.extend(matcher_lines)
    lines.extend(
        [
            "",
            "async def _compiled_http_handler(",
            "    scope: HTTPScope,",
            "    receive: Receive,",
            "    send: Send,",
            ") -> None:",
            "    match = _MATCHER.match(scope['method'], scope['path'])",
            "    if match.status == 'matched' and match.target is not None:",
            "        handler = cast(",
            "            'Callable[[HTTPScope, Receive, Send, dict[str, str]], Awaitable[None]]',",
            "            match.target,",
            "        )",
            "        await handler(scope, receive, send, match.path_params)",
            "        return",
            "    if match.status == 'method_not_allowed':",
            "        raise HTTPException(",
            "            405,",
            "            f\"Method {scope['method']} not allowed for {scope['path']!r}.\",",
            '            headers={"Allow": ", ".join(match.allowed_methods)},',
            '            error_code="method_not_allowed",',
            "        )",
            "    raise HTTPException(404, 'Not Found', error_code='not_found')",
            "",
            "",
            "def create_compiled_app(config: ShetabConfig | None = None) -> Shetab:",
            '    """Instantiate a Shetab application backed by precompiled AOT handlers."""',
            "    return Shetab(config=config, http_handler=_compiled_http_handler)",
            "",
            "",
            "app = create_compiled_app()",
            "",
        ]
    )
    # Insert Callable import cleanly if needed in _compiled_http_handler cast.
    return "\n".join(lines).replace(
        "from collections.abc import Awaitable",
        "from collections.abc import Awaitable, Callable",
        1,
    )


def coerce_int(raw: str, param_name: str) -> int:
    """Parse an integer query or path string strictly."""
    try:
        return int(raw)
    except ValueError as exc:
        raise HTTPException(
            422,
            f"Invalid integer value {raw!r} for parameter {param_name!r}.",
            error_code="validation_error",
        ) from exc


def coerce_float(raw: str, param_name: str) -> float:
    """Parse a float query or path string strictly."""
    try:
        return float(raw)
    except ValueError as exc:
        raise HTTPException(
            422,
            f"Invalid float value {raw!r} for parameter {param_name!r}.",
            error_code="validation_error",
        ) from exc


def coerce_uuid(raw: str, param_name: str) -> UUID:
    """Parse a UUID query or path string strictly."""
    try:
        return UUID(raw)
    except ValueError as exc:
        raise HTTPException(
            422,
            f"Invalid UUID value {raw!r} for parameter {param_name!r}.",
            error_code="validation_error",
        ) from exc


def render_manifest_json(registry: RouteRegistry) -> str:
    """Render deterministic static route manifest JSON using relative paths only."""
    routes = registry.freeze()
    payload = {
        "schema_version": 1,
        "route_count": len(routes),
        "routes": [
            {
                "method": route_def.method,
                "path": route_def.normalized_path,
                "name": route_def.name,
                "status_code": route_def.status_code,
                "async": route_def.is_async,
                "tags": list(route_def.tags),
                "handler": f"{route_def.handler_module}:{route_def.handler_qualname}",
                "path_params": [p.name for p in route_def.path_params],
                "query_params": [q.name for q in route_def.query_params],
                "has_body": route_def.body_param is not None,
                "source_file": route_def.source_file,
            }
            for route_def in routes
        ],
    }
    return json.dumps(payload, indent=2) + "\n"


def build_compiled_artifacts(
    registry: RouteRegistry,
    *,
    output_dir: Path,
    max_body_bytes: int = 1_048_576,
) -> BuildArtifactResult:
    """Write compiled_app.py and manifest.json into *output_dir*."""
    routes = registry.freeze()
    output_dir.mkdir(parents=True, exist_ok=True)
    compiled_app_path = output_dir / "compiled_app.py"
    manifest_path = output_dir / "manifest.json"

    compiled_source = render_compiled_app_source(registry, max_body_bytes=max_body_bytes)
    manifest_source = render_manifest_json(registry)

    compiled_app_path.write_text(compiled_source, encoding="utf-8")
    manifest_path.write_text(manifest_source, encoding="utf-8")

    return BuildArtifactResult(
        compiled_app_path=compiled_app_path,
        manifest_path=manifest_path,
        route_count=len(routes),
    )
