"""Static Site Generation (SSG) engine and build-time page pre-renderer."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import cast, get_type_hints
from urllib.parse import quote
from uuid import UUID

from shetabpy.core.asgi import ASGIEvent, HTTPScope, Receive, Send, send_html_bytes
from shetabpy.core.metadata import RenderMode, RouteDefinition
from shetabpy.di.container import DIContainer, RequestScope
from shetabpy.di.resolver import DependencyGraph
from shetabpy.di.scopes import extract_inject_type
from shetabpy.exceptions import CompilationError, ConfigurationError, RenderError
from shetabpy.http.response import Response
from shetabpy.rendering.html import SafeHTML
from shetabpy.rendering.react.renderer import ReactRenderer
from shetabpy.rendering.react.runtime import NodeSSRPool
from shetabpy.rendering.react.types import React, ReactConfig
from shetabpy.rendering.registry import RenderRegistry
from shetabpy.rendering.templates.engine import JinjaTemplateEngine, Template, TemplateConfig


@dataclass(frozen=True, slots=True)
class SSGPageRecord:
    """Metadata for a single statically pre-rendered HTML page."""

    url_path: str
    file_path: str
    source_route: str
    sha256: str
    revalidate: int | None = None


def _coerce_ssg_param(raw: object, target_type: object, name: str) -> object:
    if target_type is str:
        return str(raw)
    if target_type is int:
        if isinstance(raw, int) and not isinstance(raw, bool):
            return raw
        try:
            return int(str(raw))
        except ValueError as exc:
            raise CompilationError(f"Invalid integer SSG path parameter {name!r}: {raw!r}") from exc
    if target_type is float:
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
        try:
            return float(str(raw))
        except ValueError as exc:
            raise CompilationError(f"Invalid float SSG path parameter {name!r}: {raw!r}") from exc
    if target_type is bool:
        if isinstance(raw, bool):
            return raw
        norm = str(raw).strip().lower()
        if norm in {"1", "true", "yes"}:
            return True
        if norm in {"0", "false", "no"}:
            return False
        raise CompilationError(f"Invalid boolean SSG path parameter {name!r}: {raw!r}")
    if target_type is UUID:
        if isinstance(raw, UUID):
            return raw
        try:
            return UUID(str(raw))
        except ValueError as exc:
            raise CompilationError(f"Invalid UUID SSG path parameter {name!r}: {raw!r}") from exc
    return raw


def _format_static_url(
    route_def: RouteDefinition,
    raw_params: Mapping[str, object],
) -> tuple[str, dict[str, object]]:
    coerced: dict[str, object] = {}
    url_segments: list[str] = []
    param_specs = {p.name: p for p in route_def.path_params}

    if route_def.normalized_path == "/":
        return ("/", coerced)

    for seg in route_def.normalized_path.split("/")[1:]:
        if seg.startswith("{") and seg.endswith("}"):
            pname = seg[1:-1]
            if pname not in raw_params:
                raise CompilationError(
                    f"SSG static_paths for {route_def.normalized_path!r} omitted "
                    f"parameter {pname!r}."
                )
            raw_val = raw_params[pname]
            coerced_val = _coerce_ssg_param(raw_val, param_specs[pname].annotation, pname)
            coerced[pname] = coerced_val
            seg_str = str(coerced_val)
            if not seg_str or "/" in seg_str or "\\" in seg_str or seg_str in {".", ".."}:
                raise CompilationError(
                    f"Unsafe SSG path parameter value {seg_str!r} for {pname!r} "
                    f"on route {route_def.normalized_path!r}."
                )
            url_segments.append(quote(seg_str, safe="-_.~"))
        else:
            url_segments.append(seg)

    return ("/" + "/".join(url_segments), coerced)


def _output_file_for_url(static_dir: Path, url_path: str) -> Path:
    root = static_dir.resolve()
    if url_path == "/":
        candidate = (static_dir / "index.html").resolve()
    else:
        parts = [p for p in url_path.split("/") if p]
        if any(p in {".", ".."} or "\\" in p or "\x00" in p for p in parts):
            raise CompilationError(f"Unsafe SSG output URL path {url_path!r}.")
        candidate = static_dir.joinpath(*parts, "index.html").resolve()
    if not candidate.is_relative_to(root):
        raise CompilationError(f"SSG output path escaped static directory for {url_path!r}.")
    return candidate


async def _resolve_static_path_entries(
    route_def: RouteDefinition,
    req_scope: RequestScope | None,
) -> list[dict[str, object]]:
    if not route_def.path_params:
        return [{}]

    provider = route_def.static_paths
    if provider is None:
        raise CompilationError(
            f"Parameterized SSG route {route_def.normalized_path!r} is missing static_paths."
        )

    sig = inspect.signature(provider)
    try:
        hints = get_type_hints(provider, include_extras=True)
    except Exception:
        hints = {}

    call_kwargs: dict[str, object] = {}
    for param in sig.parameters.values():
        if param.name in hints:
            is_inject, token = extract_inject_type(hints[param.name])
            if is_inject:
                if req_scope is None:
                    raise CompilationError(
                        f"SSG static_paths for {route_def.normalized_path!r} uses DI, "
                        "but no DIContainer is available."
                    )
                call_kwargs[param.name] = await req_scope.resolve_token(token)

    if inspect.iscoroutinefunction(provider):
        raw_items = await cast("Awaitable[object]", provider(**call_kwargs))
    else:
        raw_items = await asyncio.to_thread(provider, **call_kwargs)

    if isinstance(raw_items, (str, bytes, Mapping)) or not isinstance(raw_items, Iterable):
        raise CompilationError(
            f"static_paths for {route_def.normalized_path!r} must return an iterable of "
            "param dicts or scalar path values."
        )

    entries: list[dict[str, object]] = []
    single_param = route_def.path_params[0].name if len(route_def.path_params) == 1 else None
    for item in cast("Iterable[object]", raw_items):
        if isinstance(item, Mapping):
            entries.append(dict(cast("Mapping[str, object]", item)))
        elif single_param is not None:
            entries.append({single_param: item})
        else:
            raise CompilationError(
                f"Multi-parameter SSG route {route_def.normalized_path!r} requires "
                "static_paths items to be mappings."
            )
    return entries


async def _capture_response_bytes(response: Response, url_path: str) -> bytes:
    scope: HTTPScope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": url_path,
        "query_string": b"",
        "headers": (),
    }

    async def empty_receive() -> ASGIEvent:
        return {"type": "http.disconnect"}

    chunks: list[bytes] = []

    async def capture_send(message: dict[str, object]) -> None:
        if message.get("type") == "http.response.body":
            body = message.get("body", b"")
            if isinstance(body, bytes) and body:
                chunks.append(body)

    await response(scope, empty_receive, capture_send)
    return b"".join(chunks)


async def _invoke_ssg_handler(
    route_def: RouteDefinition,
    path_kwargs: Mapping[str, object],
    req_scope: RequestScope | None,
) -> object:
    if route_def.controller_cls is not None:
        ctrl_kwargs: dict[str, object] = {}
        for c_spec in route_def.controller_di_params:
            if req_scope is None:
                raise CompilationError("SSG controller DI requires a DIContainer.")
            ctrl_kwargs[c_spec.name] = await req_scope.resolve_token(c_spec.annotation)
        ctrl_inst = route_def.controller_cls(**ctrl_kwargs)
        target: Callable[..., object] = getattr(ctrl_inst, route_def.handler.__name__)
    else:
        target = route_def.handler

    kwargs: dict[str, object] = dict(path_kwargs)
    for d_spec in route_def.di_params:
        if req_scope is None:
            raise CompilationError("SSG handler DI requires a DIContainer.")
        kwargs[d_spec.name] = await req_scope.resolve_token(d_spec.annotation)

    if route_def.is_async:
        return await cast("Awaitable[object]", target(**kwargs))
    return await asyncio.to_thread(target, **kwargs)


class DynamicSSGEngine:
    """Dev/in-memory RenderEngine for `render='ssg'` routes prior to AOT static generation."""

    mode: RenderMode = "ssg"

    def __init__(
        self,
        *,
        render_registry: RenderRegistry | None = None,
        templates_config: TemplateConfig | None = None,
    ) -> None:
        self._render_registry: RenderRegistry | None = render_registry
        self._templates_config: TemplateConfig | None = templates_config
        self._fallback_template_engine: JinjaTemplateEngine | None = None

    async def render(
        self,
        value: object,
        *,
        scope: HTTPScope,
        receive: Receive,
        send: Send,
        status_code: int,
    ) -> None:
        """Render an SSG route result dynamically during dev or in-memory execution."""
        if isinstance(value, Response):
            await value(scope, receive, send)
            return
        if isinstance(value, SafeHTML):
            await send_html_bytes(send, status_code, value.value.encode("utf-8"))
            return
        if isinstance(value, Template):
            engine = (
                self._render_registry.get("template") if self._render_registry is not None else None
            )
            if engine is None:
                if self._fallback_template_engine is None:
                    self._fallback_template_engine = JinjaTemplateEngine(self._templates_config)
                engine = self._fallback_template_engine
            await engine.render(
                value,
                scope=scope,
                receive=receive,
                send=send,
                status_code=status_code,
            )
            return
        if isinstance(value, React):
            if self._render_registry is None:
                raise ConfigurationError(
                    "React SSG route requires ReactConfig / RenderRegistry configuration."
                )
            engine = self._render_registry.require("react")
            await engine.render(
                value,
                scope=scope,
                receive=receive,
                send=send,
                status_code=status_code,
            )
            return
        raise RenderError(
            f"Route with render='ssg' returned unsupported type {type(value).__name__!r}. "
            "Return HTML, SafeHTML, Template, React, or Response."
        )


async def generate_static_pages_async(
    routes: Sequence[RouteDefinition],
    *,
    output_dir: Path,
    di_graph: DependencyGraph | None = None,
    templates_config: TemplateConfig | None = None,
    compiled_templates_dir: str | None = None,
    react_config: ReactConfig | None = None,
    default_mode: RenderMode | None = None,
) -> tuple[SSGPageRecord, ...]:
    """Pre-render all `render='ssg'` routes into `<output_dir>/static/`."""
    ssg_routes = [
        r for r in routes if (r.render_mode if r.render_mode is not None else default_mode) == "ssg"
    ]
    if not ssg_routes:
        return ()

    static_dir = output_dir / "static"
    static_dir.mkdir(parents=True, exist_ok=True)

    container = DIContainer(di_graph) if di_graph is not None else None
    template_engine: JinjaTemplateEngine | None = None
    react_pool: NodeSSRPool | None = None
    react_renderer: ReactRenderer | None = None
    seen_urls: dict[str, str] = {}
    records: list[SSGPageRecord] = []

    def _get_template_engine() -> JinjaTemplateEngine:
        nonlocal template_engine
        if template_engine is None:
            if templates_config is not None:
                cfg = TemplateConfig(
                    directories=templates_config.directories,
                    autoescape=templates_config.autoescape,
                    strict_undefined=templates_config.strict_undefined,
                    auto_reload=False if compiled_templates_dir else templates_config.auto_reload,
                    compiled_dir=compiled_templates_dir or templates_config.compiled_dir,
                )
            else:
                cfg = TemplateConfig(
                    auto_reload=False if compiled_templates_dir else None,
                    compiled_dir=compiled_templates_dir,
                )
            template_engine = JinjaTemplateEngine(cfg)
        return template_engine

    async def _get_react_renderer() -> ReactRenderer:
        nonlocal react_pool, react_renderer
        if react_renderer is None:
            cfg = react_config if react_config is not None else ReactConfig()
            react_pool = NodeSSRPool(cfg)
            await react_pool.startup()
            react_renderer = ReactRenderer(cfg, pool=react_pool)
        return react_renderer

    if container is not None:
        await container.startup()
    try:
        for route_def in ssg_routes:
            if container is not None:
                async with container.create_request_scope() as req_scope:
                    param_entries = await _resolve_static_path_entries(route_def, req_scope)
            else:
                param_entries = await _resolve_static_path_entries(route_def, None)

            for raw_params in param_entries:
                url_path, coerced_params = _format_static_url(route_def, raw_params)
                if url_path in seen_urls:
                    raise CompilationError(
                        f"Duplicate SSG output URL {url_path!r} generated by "
                        f"{route_def.normalized_path!r} and {seen_urls[url_path]!r}."
                    )
                seen_urls[url_path] = route_def.normalized_path

                if container is not None:
                    async with container.create_request_scope() as req_scope:
                        result = await _invoke_ssg_handler(route_def, coerced_params, req_scope)
                else:
                    result = await _invoke_ssg_handler(route_def, coerced_params, None)

                if isinstance(result, Response):
                    html_bytes = await _capture_response_bytes(result, url_path)
                elif isinstance(result, SafeHTML):
                    html_bytes = result.value.encode("utf-8")
                elif isinstance(result, Template):
                    engine = _get_template_engine()
                    html_str = await asyncio.to_thread(
                        engine.render_to_string, result.name, result.context
                    )
                    html_bytes = html_str.encode("utf-8")
                elif isinstance(result, React):
                    renderer = await _get_react_renderer()
                    html_str = await renderer.render_to_string(result)
                    html_bytes = html_str.encode("utf-8")
                else:
                    raise CompilationError(
                        f"SSG route {route_def.normalized_path!r} returned unsupported type "
                        f"{type(result).__name__!r}."
                    )

                out_file = _output_file_for_url(static_dir, url_path)
                out_file.parent.mkdir(parents=True, exist_ok=True)
                out_file.write_bytes(html_bytes)

                rel_file = (
                    (static_dir / "index.html").as_posix()
                    if url_path == "/"
                    else static_dir.joinpath(*url_path.split("/")[1:], "index.html").as_posix()
                )
                digest = hashlib.sha256(html_bytes).hexdigest()
                records.append(
                    SSGPageRecord(
                        url_path=url_path,
                        file_path=rel_file,
                        source_route=route_def.normalized_path,
                        sha256=digest,
                        revalidate=None,
                    )
                )
    finally:
        if react_pool is not None:
            await react_pool.shutdown()
        if container is not None:
            await container.shutdown()

    return tuple(sorted(records, key=lambda rec: rec.url_path))


def generate_static_pages(
    routes: Sequence[RouteDefinition],
    *,
    output_dir: Path,
    di_graph: DependencyGraph | None = None,
    templates_config: TemplateConfig | None = None,
    compiled_templates_dir: str | None = None,
    react_config: ReactConfig | None = None,
    default_mode: RenderMode | None = None,
) -> tuple[SSGPageRecord, ...]:
    """Synchronously generate static SSG HTML pages (safe even inside an active loop)."""

    async def _run() -> tuple[SSGPageRecord, ...]:
        return await generate_static_pages_async(
            routes,
            output_dir=output_dir,
            di_graph=di_graph,
            templates_config=templates_config,
            compiled_templates_dir=compiled_templates_dir,
            react_config=react_config,
            default_mode=default_mode,
        )

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_run())

    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(asyncio.run, _run()).result()


__all__ = [
    "DynamicSSGEngine",
    "SSGPageRecord",
    "generate_static_pages",
    "generate_static_pages_async",
]
