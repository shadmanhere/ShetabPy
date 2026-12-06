"""AST-filtered application module discovery and pyproject.toml scan configuration."""

from __future__ import annotations

import ast
import importlib
import importlib.util
import inspect
import pkgutil
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import cast

from shetabpy.core.lifecycle import (
    LifecycleHook,
    sort_lifecycle_hooks,
    validate_lifecycle_hook_signature,
)
from shetabpy.core.metadata import get_lifecycle_hook_metadata
from shetabpy.di.providers import get_provider_metadata, get_service_metadata
from shetabpy.exceptions import CompilationError, ConfigurationError
from shetabpy.http.csrf import CSRFConfig
from shetabpy.http.security import CORSConfig, SecurityHeadersConfig
from shetabpy.rendering.images.types import (
    DEFAULT_DEVICE_SIZES,
    DEFAULT_FORMATS,
    DEFAULT_IMAGE_SIZES,
    ImageConfig,
    ImageFormat,
    RemoteImagePattern,
)
from shetabpy.rendering.react.types import ReactConfig
from shetabpy.rendering.static import StaticMount
from shetabpy.rendering.templates.engine import TemplateConfig
from shetabpy.rendering.types import RenderingConfig
from shetabpy.routing.decorators import get_controller_metadata, get_route_metadata
from shetabpy.routing.router import Router

_SHETAB_DECORATOR_NAMES: frozenset[str] = frozenset(
    {
        "GET",
        "HEAD",
        "POST",
        "PUT",
        "PATCH",
        "DELETE",
        "route",
        "Controller",
        "Router",
        "Version",
        "Authorize",
        "Public",
        "UseMiddleware",
        "Cache",
        "CacheControl",
        "ResponseHeader",
        "RateLimit",
        "Csrf",
        "CsrfExempt",
        "OnBoot",
        "OnShutdown",
        "Service",
        "Provider",
        "Transactional",
    }
)


@dataclass(frozen=True, slots=True)
class MiddlewareRef:
    """Reference to an ASGI middleware either by module symbol or source app slot."""

    module: str
    qualname: str
    app_module: str | None = None
    app_attr: str | None = None
    app_index: int | None = None


@dataclass(frozen=True, slots=True)
class AppBuildSettings:
    """App-level HTTP, security, and middleware settings captured from a Shetab instance."""

    cors: CORSConfig | None = None
    security_headers: SecurityHeadersConfig | None = None
    middlewares: tuple[MiddlewareRef, ...] = ()
    app_name: str | None = None
    max_request_body_bytes: int | None = None
    rendering: RenderingConfig | None = None
    static_mounts: tuple[StaticMount, ...] = ()
    templates: TemplateConfig | None = None
    react: ReactConfig | None = None
    images: ImageConfig | None = None
    require_auth_by_default: bool = False
    csrf: CSRFConfig | None = None
    trusted_proxies: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DiscoveryResult:
    """Discovered route functions, controller classes, Routers, services, and providers."""

    functions: tuple[Callable[..., object], ...]
    controllers: tuple[type[object], ...]
    routers: tuple[Router, ...]
    services: tuple[type[object], ...] = ()
    providers: tuple[Callable[..., object], ...] = ()
    router_origins: tuple[tuple[int, str, str], ...] = ()
    startup_hooks: tuple[LifecycleHook, ...] = ()
    shutdown_hooks: tuple[LifecycleHook, ...] = ()
    app_settings: AppBuildSettings | None = None
    scanned_modules: tuple[str, ...] = ()
    skipped_modules: tuple[str, ...] = ()


def module_file_uses_shetab_decorators(file_path: Path) -> bool:
    """Return True if *file_path* statically references ShetabPy imports or decorators."""
    try:
        source = file_path.read_text(encoding="utf-8")
    except OSError:
        return True

    try:
        tree = ast.parse(source)
    except SyntaxError:
        # Let importlib surface real syntax errors cleanly during module import.
        return True

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "shetabpy" or alias.name.startswith("shetabpy."):
                    return True
        elif isinstance(node, ast.ImportFrom):
            if node.module is not None and (
                node.module == "shetabpy" or node.module.startswith("shetabpy.")
            ):
                return True
        elif isinstance(node, ast.Name) and node.id in _SHETAB_DECORATOR_NAMES:
            return True
    return False


def _extract_app_settings(
    module: ModuleType,
    attr_name: str,
    app_obj: object,
) -> AppBuildSettings | None:
    if isinstance(app_obj, type) or getattr(app_obj, "_shetab_app_marker", False) is not True:
        return None
    cors = cast("CORSConfig | None", getattr(app_obj, "cors_config", None))
    security_headers = cast(
        "SecurityHeadersConfig | None",
        getattr(app_obj, "security_headers_config", None),
    )
    raw_middlewares = cast("tuple[object, ...]", getattr(app_obj, "middlewares", ()))
    mw_refs: list[MiddlewareRef] = []
    for idx, mw in enumerate(raw_middlewares):
        mw_mod = getattr(mw, "__module__", None)
        mw_qual = getattr(mw, "__qualname__", None)
        if (
            isinstance(mw_mod, str)
            and isinstance(mw_qual, str)
            and "<locals>" not in mw_qual
            and "." not in mw_qual
        ):
            mw_refs.append(MiddlewareRef(module=mw_mod, qualname=mw_qual))
        else:
            mw_refs.append(
                MiddlewareRef(
                    module=module.__name__,
                    qualname=attr_name,
                    app_module=module.__name__,
                    app_attr=attr_name,
                    app_index=idx,
                )
            )

    cfg_obj = getattr(app_obj, "config", None)
    app_name_raw = getattr(cfg_obj, "app_name", None)
    app_name = app_name_raw if isinstance(app_name_raw, str) else None
    max_body_raw = getattr(cfg_obj, "max_request_body_bytes", None)
    max_body = max_body_raw if isinstance(max_body_raw, int) else None
    rendering_raw = getattr(app_obj, "rendering_config", None)
    rendering = (
        rendering_raw
        if isinstance(rendering_raw, RenderingConfig) and rendering_raw.default_mode is not None
        else None
    )
    static_raw = cast("tuple[object, ...]", getattr(app_obj, "static_mounts", ()))
    templates_raw = getattr(app_obj, "templates_config", None)
    templates_cfg = templates_raw if isinstance(templates_raw, TemplateConfig) else None
    react_raw = getattr(app_obj, "react_config", None)
    react_cfg = react_raw if isinstance(react_raw, ReactConfig) else None
    images_raw = getattr(app_obj, "images_config", None)
    images_cfg = images_raw if isinstance(images_raw, ImageConfig) else None
    require_auth_raw = getattr(cfg_obj, "require_auth_by_default", False)
    require_auth_default = require_auth_raw if isinstance(require_auth_raw, bool) else False
    trusted_proxies_raw = getattr(cfg_obj, "trusted_proxies", ())
    trusted_proxies = (
        tuple(str(x) for x in cast("tuple[object, ...]", trusted_proxies_raw))
        if isinstance(trusted_proxies_raw, tuple)
        else ()
    )
    csrf_raw = getattr(app_obj, "csrf_config", None)
    csrf_cfg = csrf_raw if isinstance(csrf_raw, CSRFConfig) else None
    return AppBuildSettings(
        cors=cors,
        security_headers=security_headers,
        middlewares=tuple(mw_refs),
        app_name=app_name,
        max_request_body_bytes=max_body,
        rendering=rendering,
        static_mounts=tuple(m for m in static_raw if isinstance(m, StaticMount)),
        templates=templates_cfg,
        react=react_cfg,
        images=images_cfg,
        require_auth_by_default=require_auth_default,
        csrf=csrf_cfg,
        trusted_proxies=trusted_proxies,
    )


def discover_from_module_object(
    module: ModuleType,
    *,
    seen_ids: set[int] | None = None,
) -> DiscoveryResult:
    """Collect route handlers, @Controller classes, and Routers defined in *module*."""
    seen: set[int] = seen_ids if seen_ids is not None else set()
    routers: list[Router] = []
    router_origins: list[tuple[int, str, str]] = []
    router_handler_ids: set[int] = set()
    captured_app_settings: AppBuildSettings | None = None

    for attr_name, attr_value in vars(module).items():
        if captured_app_settings is None:
            captured_app_settings = _extract_app_settings(module, attr_name, attr_value)
        if isinstance(attr_value, Router) and id(attr_value) not in seen:
            seen.add(id(attr_value))
            routers.append(attr_value)
            router_origins.append((id(attr_value), module.__name__, attr_name))
            for entry in attr_value.iter_entries():
                router_handler_ids.add(id(entry.handler))

    functions: list[Callable[..., object]] = []
    controllers: list[type[object]] = []
    services: list[type[object]] = []
    providers: list[Callable[..., object]] = []
    startup_hooks: list[Callable[..., object]] = []
    shutdown_hooks: list[Callable[..., object]] = []

    for attr_value in vars(module).values():
        obj_id = id(attr_value)
        if isinstance(attr_value, type):
            if getattr(attr_value, "__module__", None) != module.__name__:
                continue
            if obj_id not in seen and get_controller_metadata(attr_value) is not None:
                seen.add(obj_id)
                controllers.append(attr_value)
            elif obj_id not in seen and get_service_metadata(attr_value) is not None:
                seen.add(obj_id)
                services.append(attr_value)
        elif callable(attr_value) and getattr(attr_value, "__module__", None) == module.__name__:
            lifecycle_metas = get_lifecycle_hook_metadata(attr_value)
            if lifecycle_metas:
                try:
                    validate_lifecycle_hook_signature(attr_value)
                except ConfigurationError as exc:
                    raise CompilationError(str(exc)) from exc
                for l_meta in lifecycle_metas:
                    if l_meta.phase == "startup":
                        startup_hooks.append(attr_value)
                    else:
                        shutdown_hooks.append(attr_value)
            if obj_id in seen:
                continue
            if obj_id not in router_handler_ids and get_route_metadata(attr_value):
                seen.add(obj_id)
                functions.append(attr_value)
            elif get_provider_metadata(attr_value) is not None:
                seen.add(obj_id)
                providers.append(attr_value)

    return DiscoveryResult(
        functions=tuple(functions),
        controllers=tuple(controllers),
        routers=tuple(routers),
        services=tuple(services),
        providers=tuple(providers),
        router_origins=tuple(router_origins),
        startup_hooks=sort_lifecycle_hooks(startup_hooks, phase="startup"),
        shutdown_hooks=sort_lifecycle_hooks(shutdown_hooks, phase="shutdown"),
        app_settings=captured_app_settings,
        scanned_modules=(module.__name__,),
        skipped_modules=(),
    )


def _should_import_module_origin(origin: str | None) -> bool:
    if origin is None or origin in {"built-in", "frozen"}:
        return False
    origin_path = Path(origin)
    if origin_path.suffix != ".py":
        return True
    return module_file_uses_shetab_decorators(origin_path)


def discover_from_modules(module_names: Sequence[str]) -> DiscoveryResult:
    """Discover routes, controllers, and routers across modules using AST pre-filtering."""
    seen_ids: set[int] = set()
    all_functions: list[Callable[..., object]] = []
    all_controllers: list[type[object]] = []
    all_routers: list[Router] = []
    all_services: list[type[object]] = []
    all_providers: list[Callable[..., object]] = []
    all_router_origins: list[tuple[int, str, str]] = []
    all_startup_hooks: list[LifecycleHook] = []
    all_shutdown_hooks: list[LifecycleHook] = []
    captured_app_settings: AppBuildSettings | None = None
    scanned: list[str] = []
    skipped: list[str] = []

    candidate_names: list[str] = []
    for root_name in module_names:
        try:
            spec = importlib.util.find_spec(root_name)
        except (ImportError, ValueError) as exc:
            raise CompilationError(f"Failed to locate module {root_name!r}: {exc}") from exc
        if spec is None:
            raise CompilationError(f"Module {root_name!r} could not be found.")

        if spec.submodule_search_locations is not None:
            if _should_import_module_origin(spec.origin):
                candidate_names.append(root_name)
            else:
                skipped.append(root_name)
            for mod_info in pkgutil.walk_packages(
                spec.submodule_search_locations,
                prefix=f"{root_name}.",
            ):
                sub_spec = importlib.util.find_spec(mod_info.name)
                if sub_spec is not None and _should_import_module_origin(sub_spec.origin):
                    candidate_names.append(mod_info.name)
                else:
                    skipped.append(mod_info.name)
        elif _should_import_module_origin(spec.origin):
            candidate_names.append(root_name)
        else:
            skipped.append(root_name)

    for mod_name in dict.fromkeys(candidate_names):
        try:
            module = importlib.import_module(mod_name)
        except Exception as exc:
            raise CompilationError(f"Failed to import module {mod_name!r}: {exc}") from exc

        result = discover_from_module_object(module, seen_ids=seen_ids)
        scanned.append(mod_name)
        all_functions.extend(result.functions)
        all_controllers.extend(result.controllers)
        all_routers.extend(result.routers)
        all_services.extend(result.services)
        all_providers.extend(result.providers)
        all_router_origins.extend(result.router_origins)
        all_startup_hooks.extend(result.startup_hooks)
        all_shutdown_hooks.extend(result.shutdown_hooks)
        if captured_app_settings is None and result.app_settings is not None:
            captured_app_settings = result.app_settings

    return DiscoveryResult(
        functions=tuple(all_functions),
        controllers=tuple(all_controllers),
        routers=tuple(all_routers),
        services=tuple(all_services),
        providers=tuple(all_providers),
        router_origins=tuple(all_router_origins),
        startup_hooks=sort_lifecycle_hooks(all_startup_hooks, phase="startup"),
        shutdown_hooks=sort_lifecycle_hooks(all_shutdown_hooks, phase="shutdown"),
        app_settings=captured_app_settings,
        scanned_modules=tuple(scanned),
        skipped_modules=tuple(dict.fromkeys(skipped)),
    )


def discover_caller_module(
    skip_module_prefixes: tuple[str, ...] = ("shetabpy.",),
) -> DiscoveryResult:
    """Inspect the immediate caller module outside ShetabPy internals."""
    frame = inspect.currentframe()
    try:
        caller = frame.f_back if frame is not None else None
        while caller is not None:
            mod_name = caller.f_globals.get("__name__")
            if isinstance(mod_name, str) and not mod_name.startswith(skip_module_prefixes):
                module = inspect.getmodule(caller)
                if module is not None:
                    return discover_from_module_object(module)
            caller = caller.f_back
    finally:
        del frame

    return DiscoveryResult(
        functions=(),
        controllers=(),
        routers=(),
        scanned_modules=(),
        skipped_modules=(),
    )


def load_pyproject_scan_config(cwd: Path | None = None) -> tuple[tuple[str, ...], str]:
    """Load [tool.shetabpy] scan modules and output_dir from pyproject.toml if present."""
    base_dir = cwd if cwd is not None else Path.cwd()
    pyproject_path = base_dir / "pyproject.toml"
    if not pyproject_path.is_file():
        return ((), ".shetab")

    try:
        parsed = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise CompilationError(f"Failed to parse pyproject.toml: {exc}") from exc

    tool_raw = parsed.get("tool")
    if not isinstance(tool_raw, dict):
        return ((), ".shetab")
    tool = cast("dict[str, object]", tool_raw)
    shetab_raw = tool.get("shetabpy")
    if not isinstance(shetab_raw, dict):
        return ((), ".shetab")
    shetab_cfg = cast("dict[str, object]", shetab_raw)

    scan_raw = shetab_cfg.get("scan", ())
    if not isinstance(scan_raw, list) or not all(
        isinstance(item, str) for item in cast("list[object]", scan_raw)
    ):
        raise CompilationError("[tool.shetabpy].scan in pyproject.toml must be a list of strings.")
    scan = tuple(cast("list[str]", scan_raw))

    output_dir_raw = shetab_cfg.get("output_dir", ".shetab")
    if not isinstance(output_dir_raw, str) or not output_dir_raw.strip():
        raise CompilationError(
            "[tool.shetabpy].output_dir in pyproject.toml must be a non-empty string."
        )
    output_path = Path(output_dir_raw)
    if output_path.is_absolute():
        raise CompilationError(
            "[tool.shetabpy].output_dir must be a project-relative path, not an absolute path."
        )

    return (scan, output_dir_raw)


def _read_shetab_pyproject_table(cwd: Path | None = None) -> dict[str, object] | None:
    base_dir = cwd if cwd is not None else Path.cwd()
    pyproject_path = base_dir / "pyproject.toml"
    if not pyproject_path.is_file():
        return None
    try:
        parsed = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise CompilationError(f"Failed to parse pyproject.toml: {exc}") from exc
    tool_raw = parsed.get("tool")
    if not isinstance(tool_raw, dict):
        return None
    shetab_raw = cast("dict[str, object]", tool_raw).get("shetabpy")
    if not isinstance(shetab_raw, dict):
        return None
    return cast("dict[str, object]", shetab_raw)


def load_pyproject_templates_config(cwd: Path | None = None) -> TemplateConfig | None:
    """Load [tool.shetabpy.templates] settings from pyproject.toml if present."""
    shetab_cfg = _read_shetab_pyproject_table(cwd)
    if shetab_cfg is None:
        return None
    tpl_raw = shetab_cfg.get("templates")
    if not isinstance(tpl_raw, dict):
        return None
    tpl_cfg = cast("dict[str, object]", tpl_raw)

    dirs_raw = tpl_cfg.get("directories", ["templates"])
    if not isinstance(dirs_raw, list) or not all(
        isinstance(item, str) for item in cast("list[object]", dirs_raw)
    ):
        raise CompilationError(
            "[tool.shetabpy.templates].directories in pyproject.toml must be a list of strings."
        )
    directories = tuple(cast("list[str]", dirs_raw))
    autoescape = tpl_cfg.get("autoescape", True)
    strict_undefined = tpl_cfg.get("strict_undefined", False)
    auto_reload = tpl_cfg.get("auto_reload", None)
    if not isinstance(autoescape, bool):
        raise CompilationError("[tool.shetabpy.templates].autoescape must be a boolean.")
    if not isinstance(strict_undefined, bool):
        raise CompilationError("[tool.shetabpy.templates].strict_undefined must be a boolean.")
    if auto_reload is not None and not isinstance(auto_reload, bool):
        raise CompilationError("[tool.shetabpy.templates].auto_reload must be a boolean.")
    return TemplateConfig(
        directories=directories,
        autoescape=autoescape,
        strict_undefined=strict_undefined,
        auto_reload=auto_reload,
    )


def load_pyproject_react_config(cwd: Path | None = None) -> ReactConfig | None:
    """Load [tool.shetabpy.react] settings from pyproject.toml if present."""
    shetab_cfg = _read_shetab_pyproject_table(cwd)
    if shetab_cfg is None:
        return None
    react_raw = shetab_cfg.get("react")
    if not isinstance(react_raw, dict):
        return None
    rc = cast("dict[str, object]", react_raw)

    def _str(key: str, default: str) -> str:
        val = rc.get(key, default)
        if not isinstance(val, str) or not val.strip():
            raise CompilationError(f"[tool.shetabpy.react].{key} must be a non-empty string.")
        return val

    workers_raw = rc.get("ssr_workers", 1)
    if not isinstance(workers_raw, int) or isinstance(workers_raw, bool) or workers_raw < 1:
        raise CompilationError("[tool.shetabpy.react].ssr_workers must be a positive integer.")
    timeout_raw = rc.get("ssr_timeout_seconds", 5.0)
    if (
        not isinstance(timeout_raw, (int, float))
        or isinstance(timeout_raw, bool)
        or timeout_raw <= 0
    ):
        raise CompilationError(
            "[tool.shetabpy.react].ssr_timeout_seconds must be a positive number."
        )

    file_routing = rc.get("file_routing", False)
    if not isinstance(file_routing, bool):
        raise CompilationError("[tool.shetabpy.react].file_routing must be a boolean.")
    router = rc.get("router", True)
    if not isinstance(router, bool):
        raise CompilationError("[tool.shetabpy.react].router must be a boolean.")
    route_prefix = rc.get("route_prefix", "")
    if not isinstance(route_prefix, str):
        raise CompilationError("[tool.shetabpy.react].route_prefix must be a string.")

    return ReactConfig(
        frontend_dir=_str("frontend_dir", "frontend"),
        pages_dir=_str("pages_dir", "frontend/pages"),
        assets_url_prefix=_str("assets_url_prefix", "/_shetab/assets"),
        assets_dir=_str("assets_dir", ".shetab/assets"),
        ssr_dir=_str("ssr_dir", ".shetab/ssr"),
        ssr_workers=workers_raw,
        ssr_timeout_seconds=float(timeout_raw),
        node_executable=_str("node_executable", "node"),
        title=_str("title", "ShetabPy App"),
        file_routing=file_routing,
        router=router,
        route_prefix=route_prefix,
    )


def load_pyproject_images_config(cwd: Path | None = None) -> ImageConfig | None:
    """Load [tool.shetabpy.images] settings from pyproject.toml if present."""
    shetab_cfg = _read_shetab_pyproject_table(cwd)
    if shetab_cfg is None:
        return None
    img_raw = shetab_cfg.get("images")
    if not isinstance(img_raw, dict):
        return None
    ic = cast("dict[str, object]", img_raw)

    endpoint = ic.get("endpoint", "/_shetab/image")
    if not isinstance(endpoint, str):
        raise CompilationError("[tool.shetabpy.images].endpoint must be a string.")

    dirs_raw = ic.get("source_dirs", ["public"])
    if not isinstance(dirs_raw, list) or not all(
        isinstance(item, str) for item in cast("list[object]", dirs_raw)
    ):
        raise CompilationError("[tool.shetabpy.images].source_dirs must be a list of strings.")
    source_dirs = tuple(cast("list[str]", dirs_raw))

    cache_dir = ic.get("cache_dir", ".shetab/cache/images")
    if not isinstance(cache_dir, str):
        raise CompilationError("[tool.shetabpy.images].cache_dir must be a string.")

    def _int_tuple(key: str, default: tuple[int, ...]) -> tuple[int, ...]:
        raw_val = ic.get(key)
        if raw_val is None:
            return default
        if not isinstance(raw_val, list) or not all(
            isinstance(x, int) and not isinstance(x, bool) for x in cast("list[object]", raw_val)
        ):
            raise CompilationError(f"[tool.shetabpy.images].{key} must be a list of integers.")
        return tuple(cast("list[int]", raw_val))

    formats_raw = ic.get("formats")
    if formats_raw is None:
        formats: tuple[ImageFormat, ...] = DEFAULT_FORMATS
    elif isinstance(formats_raw, list) and all(
        item in ("image/avif", "image/webp") for item in cast("list[object]", formats_raw)
    ):
        formats = tuple(cast("list[ImageFormat]", formats_raw))
    else:
        raise CompilationError(
            "[tool.shetabpy.images].formats must be a list of 'image/avif' / 'image/webp'."
        )

    default_quality = ic.get("default_quality", 75)
    if not isinstance(default_quality, int) or isinstance(default_quality, bool):
        raise CompilationError("[tool.shetabpy.images].default_quality must be an integer.")

    minimum_cache_ttl = ic.get("minimum_cache_ttl", 60)
    if not isinstance(minimum_cache_ttl, int) or isinstance(minimum_cache_ttl, bool):
        raise CompilationError("[tool.shetabpy.images].minimum_cache_ttl must be an integer.")

    dangerously_allow_svg = ic.get("dangerously_allow_svg", False)
    if not isinstance(dangerously_allow_svg, bool):
        raise CompilationError("[tool.shetabpy.images].dangerously_allow_svg must be a boolean.")

    unoptimized = ic.get("unoptimized", False)
    if not isinstance(unoptimized, bool):
        raise CompilationError("[tool.shetabpy.images].unoptimized must be a boolean.")

    patterns_raw = ic.get("remote_patterns", [])
    remote_patterns: list[RemoteImagePattern] = []
    if not isinstance(patterns_raw, list):
        raise CompilationError("[tool.shetabpy.images].remote_patterns must be a list of tables.")
    for item in cast("list[object]", patterns_raw):
        if not isinstance(item, dict):
            raise CompilationError("[tool.shetabpy.images].remote_patterns entries must be tables.")
        p = cast("dict[str, object]", item)
        proto = p.get("protocol", "https")
        hostname = p.get("hostname")
        port = p.get("port", "")
        pathname = p.get("pathname", "/**")
        if proto not in ("http", "https") or not isinstance(hostname, str):
            raise CompilationError("[tool.shetabpy.images].remote_patterns entry is invalid.")
        if not isinstance(port, str) or not isinstance(pathname, str):
            raise CompilationError("[tool.shetabpy.images].remote_patterns entry is invalid.")
        remote_patterns.append(
            RemoteImagePattern(
                protocol="http" if proto == "http" else "https",
                hostname=hostname,
                port=port,
                pathname=pathname,
            )
        )

    return ImageConfig(
        endpoint=endpoint,
        source_dirs=source_dirs,
        cache_dir=cache_dir,
        device_sizes=_int_tuple("device_sizes", DEFAULT_DEVICE_SIZES),
        image_sizes=_int_tuple("image_sizes", DEFAULT_IMAGE_SIZES),
        formats=formats,
        default_quality=default_quality,
        minimum_cache_ttl=minimum_cache_ttl,
        dangerously_allow_svg=dangerously_allow_svg,
        remote_patterns=tuple(remote_patterns),
        unoptimized=unoptimized,
    )
