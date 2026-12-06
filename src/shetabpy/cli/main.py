"""ShetabPy CLI (`shetabpy`) entrypoint for build, check, and route inspection."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tomllib
import traceback
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import cast

from shetabpy import __version__
from shetabpy.cli.scaffold import ScaffoldComponent, generate_component, generate_module
from shetabpy.cli.skills import (
    DEFAULT_SKILLS_DIR,
    inspect_skills_status,
    install_or_update_skills,
)
from shetabpy.cli.watcher import DevBuildWatcher
from shetabpy.config import ShetabConfig
from shetabpy.core.compiler import (
    build_application_bundle,
    build_compiled_artifacts,
    build_registry,
)
from shetabpy.core.discovery import (
    load_pyproject_react_config,
    load_pyproject_scan_config,
    load_pyproject_templates_config,
)
from shetabpy.core.metadata import RouteDefinition
from shetabpy.deployment.adapters import (
    PersistentWorkerAdapter,
    RuntimeProfile,
    load_compiled_app_from_path,
)
from shetabpy.exceptions import CLIError, ShetabError
from shetabpy.rendering.react.bundler import FRONTEND_EXTENSIONS, validate_react_references
from shetabpy.rendering.react.types import ReactConfig
from shetabpy.rendering.templates.compiler import (
    TEMPLATE_EXTENSIONS,
    validate_template_references,
)
from shetabpy.rendering.templates.engine import TemplateConfig
from shetabpy.typescript import render_openapi_json, render_typescript_definitions


def _ensure_cwd_on_sys_path() -> None:
    cwd_str = str(Path.cwd())
    if cwd_str not in sys.path:
        sys.path.insert(0, cwd_str)


def _resolve_scan_and_output(
    scan_args: Sequence[str] | None,
    output_arg: str | None = None,
) -> tuple[tuple[str, ...], Path]:
    pyproject_scan, pyproject_output = load_pyproject_scan_config()
    scan_modules = tuple(scan_args) if scan_args else pyproject_scan
    if not scan_modules:
        raise CLIError(
            "No modules specified to scan. Pass --scan <module> or configure "
            "[tool.shetabpy].scan in pyproject.toml."
        )

    raw_output = output_arg if output_arg is not None else pyproject_output
    output_path = Path(raw_output)
    if output_path.is_absolute():
        raise CLIError("Output directory must be a project-relative path, not absolute.")
    return (scan_modules, output_path)


def _format_routes_table(routes: tuple[RouteDefinition, ...]) -> str:
    if not routes:
        return "No routes registered."

    headers = ("METHOD", "PATH", "NAME", "STATUS", "MODE", "RENDER", "HANDLER")
    rows = [
        (
            r.method,
            r.normalized_path,
            r.name,
            str(r.status_code),
            "async" if r.is_async else "sync",
            r.render_mode or "json",
            f"{r.handler_module}:{r.handler_qualname}",
        )
        for r in routes
    ]
    widths = [
        max(len(headers[idx]), *(len(row[idx]) for row in rows)) for idx in range(len(headers))
    ]
    lines = [
        "  ".join(headers[idx].ljust(widths[idx]) for idx in range(len(headers))),
        "  ".join("-" * widths[idx] for idx in range(len(headers))),
    ]
    for row in rows:
        lines.append("  ".join(row[idx].ljust(widths[idx]) for idx in range(len(headers))))
    return "\n".join(lines)


def _cmd_build(args: argparse.Namespace) -> int:
    _ensure_cwd_on_sys_path()
    scan_arg: list[str] | None = getattr(args, "scan", None)
    output_arg: str | None = getattr(args, "output", None)
    scan_modules, output_dir = _resolve_scan_and_output(scan_arg, output_arg)

    config = ShetabConfig()
    bundle = build_application_bundle(scan=scan_modules, config=config)
    max_body = (
        bundle.app_settings.max_request_body_bytes
        if bundle.app_settings is not None
        and bundle.app_settings.max_request_body_bytes is not None
        else config.max_request_body_bytes
    )
    build_ssg = bool(getattr(args, "ssg", True))
    result = build_compiled_artifacts(
        bundle.registry,
        output_dir=output_dir,
        di_graph=bundle.di_graph,
        max_body_bytes=max_body,
        app_settings=bundle.app_settings,
        build_ssg=build_ssg,
        startup_hooks=bundle.startup_hooks,
        shutdown_hooks=bundle.shutdown_hooks,
    )
    ssg_suffix = f", {result.ssg_count} static page(s)" if result.ssg_count else ""
    print(
        f"Built {result.route_count} route(s){ssg_suffix}: "
        f"{result.compiled_app_path.as_posix()}, "
        f"{result.manifest_path.as_posix()}, "
        f"{result.types_path.as_posix()}, "
        f"{result.openapi_path.as_posix()}"
    )
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    _ensure_cwd_on_sys_path()
    scan_arg: list[str] | None = getattr(args, "scan", None)
    scan_modules, _ = _resolve_scan_and_output(scan_arg)

    bundle = build_application_bundle(scan=scan_modules)
    default_mode = (
        bundle.app_settings.rendering.default_mode
        if bundle.app_settings is not None and bundle.app_settings.rendering is not None
        else None
    )
    if any((r.render_mode or default_mode) == "template" for r in bundle.registry.routes) or (
        bundle.app_settings is not None and bundle.app_settings.templates is not None
    ):
        tpl_cfg = (
            (bundle.app_settings.templates if bundle.app_settings is not None else None)
            or load_pyproject_templates_config()
            or TemplateConfig()
        )
        validate_template_references(bundle.registry.routes, tpl_cfg)
    if (
        any((r.render_mode or default_mode) == "react" for r in bundle.registry.routes)
        or (bundle.app_settings is not None and bundle.app_settings.react is not None)
        or load_pyproject_react_config() is not None
    ):
        react_cfg = (
            (bundle.app_settings.react if bundle.app_settings is not None else None)
            or load_pyproject_react_config()
            or ReactConfig()
        )
        validate_react_references(bundle.registry.routes, react_cfg)
    print(
        f"Check passed: {len(bundle.registry.routes)} route(s) and "
        f"{len(bundle.di_graph.providers)} provider(s) validated across "
        f"{len(scan_modules)} target(s)."
    )
    return 0


def _cmd_routes(args: argparse.Namespace) -> int:
    _ensure_cwd_on_sys_path()
    scan_arg: list[str] | None = getattr(args, "scan", None)
    as_json = bool(getattr(args, "json", False))
    scan_modules, _ = _resolve_scan_and_output(scan_arg)

    bundle = build_application_bundle(scan=scan_modules)
    registry = bundle.registry
    if as_json:
        payload = [
            {
                "method": r.method,
                "path": r.normalized_path,
                "name": r.name,
                "status_code": r.status_code,
                "async": r.is_async,
                "render_mode": r.render_mode or "json",
                "version": r.version,
                "include_in_schema": r.include_in_schema,
                "tags": list(r.tags),
                "handler": f"{r.handler_module}:{r.handler_qualname}",
            }
            for r in registry.routes
        ]
        print(json.dumps(payload, indent=2))
    else:
        print(_format_routes_table(registry.routes))
    return 0


def _cmd_generate_types(args: argparse.Namespace) -> int:
    _ensure_cwd_on_sys_path()
    scan_arg: list[str] | None = getattr(args, "scan", None)
    output_arg: str | None = getattr(args, "output", None)
    openapi_arg: str | None = getattr(args, "openapi", None)
    no_openapi = bool(getattr(args, "no_openapi", False))

    scan_modules, default_dir = _resolve_scan_and_output(scan_arg)
    types_path = Path(output_arg) if output_arg is not None else default_dir / "types.ts"
    if types_path.is_absolute():
        raise CLIError("TypeScript output path must be a project-relative path, not absolute.")

    openapi_path = Path(openapi_arg) if openapi_arg is not None else default_dir / "openapi.json"
    if not no_openapi and openapi_path.is_absolute():
        raise CLIError("OpenAPI output path must be a project-relative path, not absolute.")

    registry = build_registry(scan=scan_modules)
    types_path.parent.mkdir(parents=True, exist_ok=True)
    types_path.write_text(render_typescript_definitions(registry), encoding="utf-8")

    generated = [types_path.as_posix()]
    if not no_openapi:
        openapi_path.parent.mkdir(parents=True, exist_ok=True)
        openapi_path.write_text(render_openapi_json(registry), encoding="utf-8")
        generated.append(openapi_path.as_posix())

    print(f"Generated {len(registry.routes)} route contract(s): {', '.join(generated)}")
    return 0


def _cmd_dev(args: argparse.Namespace) -> int:
    _ensure_cwd_on_sys_path()
    cfg = ShetabConfig()
    app_arg: str | None = getattr(args, "app", None)
    scan_arg: list[str] | None = getattr(args, "scan", None)
    host: str = getattr(args, "host", None) or cfg.host
    port_arg: int | None = getattr(args, "port", None)
    port: int = port_arg if port_arg is not None else cfg.port
    reload_enabled = not bool(getattr(args, "no_reload", False))

    profile = RuntimeProfile(
        mode="persistent",
        host=host,
        port=port,
        workers=1,
        reload=reload_enabled,
    )

    if app_arg is not None:
        PersistentWorkerAdapter.run(app_arg, profile, cfg)
        return 0

    scan_modules, output_dir = _resolve_scan_and_output(scan_arg)
    bundle = build_application_bundle(scan=scan_modules, config=cfg)
    max_body = (
        bundle.app_settings.max_request_body_bytes
        if bundle.app_settings is not None
        and bundle.app_settings.max_request_body_bytes is not None
        else cfg.max_request_body_bytes
    )
    result = build_compiled_artifacts(
        bundle.registry,
        output_dir=output_dir,
        di_graph=bundle.di_graph,
        max_body_bytes=max_body,
        app_settings=bundle.app_settings,
        startup_hooks=bundle.startup_hooks,
        shutdown_hooks=bundle.shutdown_hooks,
    )
    os.environ["SHETAB_COMPILED_APP"] = result.compiled_app_path.as_posix()
    if reload_enabled:
        tpl_cfg = (
            bundle.app_settings.templates if bundle.app_settings is not None else None
        ) or load_pyproject_templates_config()
        react_cfg = (
            bundle.app_settings.react if bundle.app_settings is not None else None
        ) or load_pyproject_react_config()
        extra_paths_list: list[Path] = []
        extra_exts: set[str] = set()
        if tpl_cfg is not None:
            for d in tpl_cfg.directories:
                p = Path(d).resolve()
                if p.exists():
                    extra_paths_list.append(p)
            if extra_paths_list:
                extra_exts.update(TEMPLATE_EXTENSIONS)
        if react_cfg is not None:
            fe_path = Path(react_cfg.frontend_dir).resolve()
            if fe_path.exists():
                extra_paths_list.append(fe_path)
                extra_exts.update(FRONTEND_EXTENSIONS)
        extra_paths = tuple(extra_paths_list)
        watch_profile = RuntimeProfile(
            mode="persistent",
            host=host,
            port=port,
            workers=1,
            reload=True,
            reload_dirs=(output_dir.as_posix(),),
        )
        with DevBuildWatcher(
            scan_modules,
            output_dir,
            extra_watch_paths=extra_paths,
            extra_extensions=frozenset(extra_exts),
        ):
            PersistentWorkerAdapter.run(
                "shetabpy.deployment.adapters:load_compiled_app_from_env",
                watch_profile,
                cfg,
                factory=True,
            )
    else:
        app_obj = load_compiled_app_from_path(result.compiled_app_path)
        PersistentWorkerAdapter.run(app_obj, profile, cfg)
    return 0


def _cmd_start(args: argparse.Namespace) -> int:
    _ensure_cwd_on_sys_path()
    cfg = ShetabConfig()
    compiled_arg: str | None = getattr(args, "compiled", None)
    _, default_dir = load_pyproject_scan_config()
    compiled_path = (
        Path(compiled_arg) if compiled_arg is not None else Path(default_dir) / "compiled_app.py"
    )
    if compiled_path.is_absolute():
        raise CLIError("Compiled app path must be a project-relative path, not absolute.")
    if not compiled_path.is_file():
        raise CLIError(
            f"Compiled artifact {compiled_path.as_posix()!r} not found. Run `shetabpy build` first."
        )

    mode_str = str(getattr(args, "mode", "persistent"))
    if mode_str == "ephemeral":
        app_obj = load_compiled_app_from_path(compiled_path)
        print(
            f"Ephemeral entrypoint ready: {compiled_path.as_posix()} "
            f"(app={app_obj.config.app_name})"
        )
        return 0

    host: str = getattr(args, "host", None) or cfg.host
    port_arg: int | None = getattr(args, "port", None)
    port: int = port_arg if port_arg is not None else cfg.port
    workers_arg: int | None = getattr(args, "workers", None)
    workers: int = workers_arg if workers_arg is not None else cfg.workers

    profile = RuntimeProfile(
        mode="persistent",
        host=host,
        port=port,
        workers=workers,
        reload=False,
    )
    if workers > 1:
        os.environ["SHETAB_COMPILED_APP"] = compiled_path.as_posix()
        PersistentWorkerAdapter.run(
            "shetabpy.deployment.adapters:load_compiled_app_from_env",
            profile,
            cfg,
            factory=True,
        )
    else:
        app_obj = load_compiled_app_from_path(compiled_path)
        PersistentWorkerAdapter.run(app_obj, profile, cfg)
    return 0


def _is_shetabpy_source_checkout(directory: Path) -> bool:
    pyproject_path = directory / "pyproject.toml"
    if not pyproject_path.is_file():
        return False
    try:
        parsed = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return False
    project_raw = parsed.get("project")
    if not isinstance(project_raw, dict):
        return False
    project = cast("dict[str, object]", project_raw)
    return project.get("name") == "shetabpy"


def _render_env_example(app_name: str) -> str:
    """Render a documented `.env.example` covering all ShetabPy configuration keys."""
    return f"""# ==============================================================================
# Application & Server Configuration (ShetabConfig, prefix: SHETAB_)
# ==============================================================================

# Application display name reported in OpenAPI metadata and runtime info.
# Default in ShetabConfig: "ShetabPy"
SHETAB_APP_NAME={app_name}

# Deployment environment: development | testing | staging | production.
# In "production", internal exception details are never exposed even if debug=true.
SHETAB_ENVIRONMENT=development

# Enable debug mode (true | false).
# Exposes internal error details in HTTP responses only when environment != production.
SHETAB_DEBUG=false

# Bind host address for `shetabpy dev` and `shetabpy start`.
# Use 0.0.0.0 when running inside containers or production servers.
SHETAB_HOST=127.0.0.1

# TCP port to listen on (integer between 1 and 65535).
SHETAB_PORT=8000

# Number of Uvicorn worker processes for `shetabpy start` (integer >= 1).
# Ignored by `shetabpy dev`, which always runs a single reloadable worker.
SHETAB_WORKERS=1

# Minimum log severity: DEBUG | INFO | WARNING | ERROR | CRITICAL.
SHETAB_LOG_LEVEL=INFO

# Log output format: text (human-readable) | json (structured single-line JSON).
SHETAB_LOG_FORMAT=text

# Maximum allowed HTTP request body size in bytes (integer >= 1).
# Default is 1048576 (1 MiB); requests exceeding this return HTTP 413.
SHETAB_MAX_REQUEST_BODY_BYTES=1048576

# Require authentication by default for all routes not marked @Public (true | false).
# When true, routes without @Authorize still require a valid AuthIdentity unless @Public.
SHETAB_REQUIRE_AUTH_BY_DEFAULT=false

# Comma-separated or JSON list of trusted proxy IPs or CIDRs (or '*' for any proxy).
# Only forwarded headers from immediate peers matching these entries affect Request.client_ip.
SHETAB_TRUSTED_PROXIES=

# ==============================================================================
# AOT Runtime Entrypoint (shetabpy.deployment.adapters)
# ==============================================================================

# Project-relative path to the compiled AOT artifact loaded by
# `load_compiled_app_from_env` for multi-worker `shetabpy start`,
# auto-reload `shetabpy dev`, and container entrypoints.
SHETAB_COMPILED_APP=.shetab/compiled_app.py

# ==============================================================================
# Database Configuration (DatabaseConfig, prefix: SHETAB_DB_, optional [db] extra)
# ==============================================================================

# Async SQLAlchemy database connection URL.
# Examples:
#   sqlite+aiosqlite:///./app.db
#   postgresql+asyncpg://user:password@localhost:5432/dbname
SHETAB_DB_URL=sqlite+aiosqlite:///:memory:

# Log all generated SQL statements via SQLAlchemy engine echo (true | false).
SHETAB_DB_ECHO=false

# Persistent connection pool size (integer >= 1).
# Ignored for SQLite URLs or when SHETAB_DB_USE_NULL_POOL=true.
SHETAB_DB_POOL_SIZE=5

# Maximum temporary overflow connections beyond SHETAB_DB_POOL_SIZE (integer >= 0).
SHETAB_DB_MAX_OVERFLOW=10

# Seconds to wait for a pooled connection before raising a timeout error (float > 0).
SHETAB_DB_POOL_TIMEOUT=30.0

# Seconds before recycling a pooled connection (integer >= -1; -1 disables recycling).
SHETAB_DB_POOL_RECYCLE=1800

# Test pooled connections for liveness before checkout (true | false).
SHETAB_DB_POOL_PRE_PING=true

# Disable connection pooling and use SQLAlchemy NullPool (true | false).
# Recommended true for serverless/ephemeral workloads.
SHETAB_DB_USE_NULL_POOL=false

# Automatically commit open transactions when a request-scoped AsyncSession exits
# without error (true | false). Default false; explicit `transaction()` is recommended.
SHETAB_DB_AUTO_COMMIT=false

# ==============================================================================
# Cache Configuration (CacheConfig, prefix: SHETAB_CACHE_)
# ==============================================================================

# Cache backend implementation: filesystem | memory | redis | noop | pkg.mod:factory.
# Default is filesystem (safe for 500MB/1-vCPU VPS; switch to redis for Kubernetes).
SHETAB_CACHE_BACKEND=filesystem

# Directory where FilesystemCacheBackend stores sharded cache files (used when backend=filesystem).
SHETAB_CACHE_DIR=.shetab/cache

# Maximum total cached bytes on disk for filesystem backend (integer >= 1; default 100 MiB).
SHETAB_CACHE_MAX_BYTES=104857600

# Maximum number of entries in filesystem or memory cache backends (integer >= 1).
SHETAB_CACHE_MAX_ENTRIES=10000

# Redis connection URL (required when backend=redis, e.g. redis://localhost:6379/0).
SHETAB_CACHE_URL=

# Key prefix prepended to keys stored by RedisCacheBackend.
SHETAB_CACHE_KEY_PREFIX=shetab:

# Default @Cache TTL in seconds when ttl= is omitted on the decorator (integer >= 1).
SHETAB_CACHE_DEFAULT_TTL=300

# Fail open on cache backend read/write errors instead of failing the HTTP request (true | false).
SHETAB_CACHE_FAIL_OPEN=true

# Redis socket connect/read timeout in seconds (float > 0; used when backend=redis).
SHETAB_CACHE_SOCKET_TIMEOUT=2.0

# ==============================================================================
# Rate Limit Configuration (RateLimitConfig, prefix: SHETAB_RATE_LIMIT_)
# ==============================================================================

# Rate limit backend: cache | memory | filesystem | redis | noop | pkg.mod:factory.
# Default is 'cache' (delegates to CacheBackend with isolated key_prefix).
SHETAB_RATE_LIMIT_BACKEND=cache

# Master kill-switch for @RateLimit enforcement (true | false).
SHETAB_RATE_LIMIT_ENABLED=true

# Key prefix prepended to all rate-limit bucket counters.
SHETAB_RATE_LIMIT_KEY_PREFIX=shetab:rl:

# Directory used when SHETAB_RATE_LIMIT_BACKEND=filesystem.
SHETAB_RATE_LIMIT_DIR=.shetab/ratelimit

# Dedicated Redis URL when SHETAB_RATE_LIMIT_BACKEND=redis.
# Falls back to CacheConfig URL when using backend=cache.
SHETAB_RATE_LIMIT_URL=

# Maximum bucket entries when using dedicated memory or filesystem backends (integer >= 1).
SHETAB_RATE_LIMIT_MAX_ENTRIES=50000

# Allow requests through if the rate-limit backend errors (true | false).
SHETAB_RATE_LIMIT_FAIL_OPEN=true
"""


def _cmd_generate_module(args: argparse.Namespace) -> int:
    name: str = str(getattr(args, "name", ""))
    dir_arg: str | None = getattr(args, "dir", None)
    package_arg: str | None = getattr(args, "package", None)
    force = bool(getattr(args, "force", False))

    result = generate_module(
        name,
        dir_arg=dir_arg,
        package_arg=package_arg,
        force=force,
    )
    created_list = ", ".join(p.as_posix() for p in result.created_files)
    print(f"Generated module {name!r}: {created_list}")
    return 0


def _make_component_handler(kind: ScaffoldComponent) -> Callable[[argparse.Namespace], int]:
    def _handler(args: argparse.Namespace) -> int:
        name: str = str(getattr(args, "name", ""))
        dir_arg: str | None = getattr(args, "dir", None)
        package_arg: str | None = getattr(args, "package", None)
        force = bool(getattr(args, "force", False))

        result = generate_component(
            kind,
            name,
            dir_arg=dir_arg,
            package_arg=package_arg,
            force=force,
        )
        created_list = ", ".join(p.as_posix() for p in result.created_files)
        print(f"Generated {kind} {name!r}: {created_list}")
        return 0

    return _handler


def _add_scaffold_target_args(cmd_parser: argparse.ArgumentParser) -> None:
    cmd_parser.add_argument(
        "name",
        help="Feature/module name or slash-separated relative path (e.g. users, billing/invoices).",
    )
    cmd_parser.add_argument(
        "--dir",
        default=None,
        help="Project-relative base directory override (e.g. src/my_app).",
    )
    cmd_parser.add_argument(
        "--package",
        default=None,
        help="Target Python package name (defaults to [tool.shetabpy].scan[0]).",
    )
    cmd_parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing generated files if present.",
    )


def _cmd_new(args: argparse.Namespace) -> int:
    raw_name: str = str(getattr(args, "name", "")).strip()
    if not raw_name or "/" in raw_name or "\\" in raw_name or Path(raw_name).is_absolute():
        raise CLIError(
            f"Project name {raw_name!r} must be a simple relative folder name without paths."
        )
    if raw_name in {".", ".."}:
        raise CLIError(f"Invalid project name {raw_name!r}.")

    raw_shetabpy_path: str | None = getattr(args, "shetabpy_path", None)
    uv_source_path: str | None = None
    if raw_shetabpy_path is not None:
        cleaned_source = raw_shetabpy_path.strip()
        if not cleaned_source or Path(cleaned_source).is_absolute():
            raise CLIError("ShetabPy source path must be a relative path, not absolute.")
        uv_source_path = Path(cleaned_source).as_posix()
    elif _is_shetabpy_source_checkout(Path.cwd()):
        uv_source_path = ".."

    pkg_name = re.sub(r"[^a-zA-Z0-9_]", "_", raw_name).strip("_").lower()
    if not pkg_name or not pkg_name.isidentifier():
        raise CLIError(
            f"Project name {raw_name!r} cannot be converted to a valid Python package name."
        )

    project_dir = Path(raw_name)
    if project_dir.exists() and any(project_dir.iterdir()):
        raise CLIError(f"Target directory {raw_name!r} already exists and is not empty.")

    src_pkg_dir = project_dir / "src" / pkg_name
    src_pkg_dir.mkdir(parents=True, exist_ok=True)

    uv_sources_block = (
        f'\n[tool.uv.sources]\nshetabpy = {{ path = "{uv_source_path}", editable = true }}\n'
        if uv_source_path is not None
        else ""
    )

    (project_dir / ".gitignore").write_text(
        ".venv/\n__pycache__/\n*.py[cod]\n.shetab/\n.env\n",
        encoding="utf-8",
    )
    (project_dir / ".env.example").write_text(
        _render_env_example(raw_name),
        encoding="utf-8",
    )
    (project_dir / "pyproject.toml").write_text(
        f"""[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[project]
name = "{raw_name}"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = ["shetabpy>={__version__}"]

[tool.hatch.build.targets.wheel]
packages = ["src/{pkg_name}"]

[tool.shetabpy]
scan = ["{pkg_name}"]
output_dir = ".shetab"
{uv_sources_block}""",
        encoding="utf-8",
    )
    (project_dir / "README.md").write_text(
        f"""# {raw_name}

Generated with `shetabpy new {raw_name}`.

## Configuration

Copy `.env.example` to `.env` to configure `SHETAB_*` application/server settings
and optional `SHETAB_DB_*` database settings.

## Quickstart

```bash
uv sync
uv run shetabpy dev
uv run shetabpy generate module users
uv run shetabpy build
uv run shetabpy start
```

Generate individual layer files with `shetabpy g controller|service|repository|model <name>`.

## Sample Module

This project includes a sample `items` feature module under `src/{pkg_name}/items/`
(`model.py`, `repository.py`, `service.py`, `controller.py`) exposing `/items` CRUD endpoints.

## AI Skills

Versioned AI agent skills for ShetabPy v{__version__} live in `.agents/skills/shetabpy/`.
After upgrading `shetabpy`, refresh them with:

```bash
uv run shetabpy skills update
```
""",
        encoding="utf-8",
    )
    (src_pkg_dir / "__init__.py").write_text(
        f'"""Application package for {raw_name}."""\n',
        encoding="utf-8",
    )
    (src_pkg_dir / "routes.py").write_text(
        f"""from __future__ import annotations

from shetabpy import GET, Shetab


@GET("/")
async def index() -> dict[str, str]:
    return {{"message": "Hello from {raw_name}"}}


app = Shetab(scan=["{pkg_name}"])
""",
        encoding="utf-8",
    )
    generate_module("items", cwd=project_dir, package_arg=pkg_name)
    if not bool(getattr(args, "no_skills", False)):
        install_or_update_skills(cwd=project_dir)

    print(f"Created ShetabPy project at {project_dir.as_posix()}")
    return 0


def _cmd_skills_status(args: argparse.Namespace) -> int:
    dir_arg: str | None = getattr(args, "dir", None)
    check = bool(getattr(args, "check", False))
    status = inspect_skills_status(dir_arg=dir_arg)
    installed = f"v{status.installed_version}" if status.installed_version else "none"
    print(
        f"ShetabPy AI skills status: {status.state} "
        f"(installed={installed}, target=v{status.target_version}, "
        f"dir={status.skills_dir.as_posix()})"
    )
    if status.missing_files:
        missing_str = ", ".join(p.as_posix() for p in status.missing_files)
        print(f"Missing files: {missing_str}")
    if status.modified_files:
        modified_str = ", ".join(p.as_posix() for p in status.modified_files)
        print(f"Modified files: {modified_str}")
    if check and status.state != "up_to_date":
        return 1
    return 0


def _cmd_skills_update(args: argparse.Namespace) -> int:
    dir_arg: str | None = getattr(args, "dir", None)
    force = bool(getattr(args, "force", False))
    check = bool(getattr(args, "check", False))

    if check:
        status = inspect_skills_status(dir_arg=dir_arg)
        if status.state == "up_to_date":
            print(
                f"ShetabPy AI skills are up to date (v{status.target_version}) "
                f"at {status.skills_dir.as_posix()}."
            )
            return 0
        installed = f"v{status.installed_version}" if status.installed_version else "none"
        print(
            f"ShetabPy AI skills are {status.state} at {status.skills_dir.as_posix()} "
            f"(installed={installed}, target=v{status.target_version}). "
            "Run `shetabpy skills update` to refresh."
        )
        return 1

    result = install_or_update_skills(dir_arg=dir_arg, force=force)
    if result.action == "up_to_date":
        print(
            f"ShetabPy AI skills are already up to date (v{result.current_version}) "
            f"at {result.skills_dir.as_posix()}."
        )
    elif result.action == "installed":
        print(
            f"Installed ShetabPy v{result.current_version} AI skills "
            f"at {result.skills_dir.as_posix()}."
        )
    else:
        print(
            f"Updated ShetabPy AI skills from v{result.previous_version} to "
            f"v{result.current_version} at {result.skills_dir.as_posix()}."
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Construct the root ArgumentParser for the `shetabpy` CLI."""
    parser = argparse.ArgumentParser(
        prog="shetabpy",
        description="ShetabPy AOT compiler and developer CLI.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show full tracebacks on CLI errors.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    build_parser_cmd = subparsers.add_parser(
        "build",
        help="Compile routes and emit AOT artifacts (.shetab/compiled_app.py).",
    )
    build_parser_cmd.add_argument(
        "--scan",
        action="append",
        help="Module or package name to scan (repeatable).",
    )
    build_parser_cmd.add_argument(
        "--output",
        default=None,
        help="Relative output directory for AOT build artifacts (default: .shetab).",
    )
    build_parser_cmd.add_argument(
        "--ssg",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Pre-render static SSG routes into <output>/static during build.",
    )
    build_parser_cmd.set_defaults(func=_cmd_build)

    check_parser_cmd = subparsers.add_parser(
        "check",
        help="Validate routes, signatures, and duplicate conflicts without writing files.",
    )
    check_parser_cmd.add_argument(
        "--scan",
        action="append",
        help="Module or package name to scan (repeatable).",
    )
    check_parser_cmd.set_defaults(func=_cmd_check)

    routes_parser_cmd = subparsers.add_parser(
        "routes",
        help="Inspect discovered and compiled routes.",
    )
    routes_parser_cmd.add_argument(
        "--scan",
        action="append",
        help="Module or package name to scan (repeatable).",
    )
    routes_parser_cmd.add_argument(
        "--json",
        action="store_true",
        help="Print compiled route metadata as JSON.",
    )
    routes_parser_cmd.set_defaults(func=_cmd_routes)

    generate_parser = subparsers.add_parser(
        "generate",
        aliases=["g"],
        help="Generate static artifacts, feature modules, or individual layer files.",
    )
    generate_subparsers = generate_parser.add_subparsers(dest="generate_target", required=True)
    gen_types_cmd = generate_subparsers.add_parser(
        "types",
        help="Generate TypeScript definitions and static OpenAPI JSON.",
    )
    gen_types_cmd.add_argument(
        "--scan",
        action="append",
        help="Module or package name to scan (repeatable).",
    )
    gen_types_cmd.add_argument(
        "--output",
        default=None,
        help="Relative output file path for TypeScript definitions (default: .shetab/types.ts).",
    )
    gen_types_cmd.add_argument(
        "--openapi",
        default=None,
        help="Relative output file path for OpenAPI JSON (default: .shetab/openapi.json).",
    )
    gen_types_cmd.add_argument(
        "--no-openapi",
        action="store_true",
        help="Skip emitting OpenAPI JSON.",
    )
    gen_types_cmd.set_defaults(func=_cmd_generate_types)

    gen_module_cmd = generate_subparsers.add_parser(
        "module",
        aliases=["mod"],
        help="Scaffold a feature module (model, repository, service, controller).",
    )
    _add_scaffold_target_args(gen_module_cmd)
    gen_module_cmd.set_defaults(func=_cmd_generate_module)

    component_specs: tuple[tuple[ScaffoldComponent, list[str], str], ...] = (
        ("controller", ["ctrl"], "Scaffold an @Controller HTTP route file."),
        ("service", ["svc"], "Scaffold an @Service business-logic file."),
        ("repository", ["repo"], "Scaffold an @Service repository persistence file."),
        ("model", [], "Scaffold a Pydantic DTO model file."),
    )
    for comp_kind, comp_aliases, comp_help in component_specs:
        comp_cmd = generate_subparsers.add_parser(
            comp_kind,
            aliases=comp_aliases,
            help=comp_help,
        )
        _add_scaffold_target_args(comp_cmd)
        comp_cmd.set_defaults(func=_make_component_handler(comp_kind))

    dev_cmd = subparsers.add_parser(
        "dev",
        help="Run development server with AOT compiler and auto-reload.",
    )
    dev_cmd.add_argument(
        "--app",
        default=None,
        help="Explicit ASGI import target (e.g. examples.routing_app:app).",
    )
    dev_cmd.add_argument(
        "--scan",
        action="append",
        help="Module or package name to scan (repeatable).",
    )
    dev_cmd.add_argument("--host", default=None, help="Bind host (default from SHETAB_HOST).")
    dev_cmd.add_argument("--port", type=int, default=None, help="Bind port (default SHETAB_PORT).")
    dev_cmd.add_argument(
        "--no-reload",
        action="store_true",
        help="Disable auto-reload in development server.",
    )
    dev_cmd.set_defaults(func=_cmd_dev)

    start_cmd = subparsers.add_parser(
        "start",
        help="Start production server from precompiled .shetab/compiled_app.py.",
    )
    start_cmd.add_argument(
        "--compiled",
        default=None,
        help="Relative path to compiled_app.py (default: .shetab/compiled_app.py).",
    )
    start_cmd.add_argument("--host", default=None, help="Bind host (default from SHETAB_HOST).")
    start_cmd.add_argument(
        "--port", type=int, default=None, help="Bind port (default SHETAB_PORT)."
    )
    start_cmd.add_argument(
        "--workers",
        type=int,
        default=None,
        help="Worker process count (default SHETAB_WORKERS).",
    )
    start_cmd.add_argument(
        "--mode",
        choices=["persistent", "ephemeral"],
        default="persistent",
        help="Deployment execution mode.",
    )
    start_cmd.set_defaults(func=_cmd_start)

    new_cmd = subparsers.add_parser(
        "new",
        help="Scaffold a new minimal ShetabPy project.",
    )
    new_cmd.add_argument("name", help="Relative project folder name.")
    new_cmd.add_argument(
        "--shetabpy-path",
        default=None,
        help="Relative path to a local ShetabPy checkout for `[tool.uv.sources]`.",
    )
    new_cmd.add_argument(
        "--no-skills",
        action="store_true",
        help="Skip generating versioned AI agent skills under .agents/skills/.",
    )
    new_cmd.set_defaults(func=_cmd_new)

    skills_parser = subparsers.add_parser(
        "skills",
        help="Inspect or update versioned ShetabPy AI agent skills.",
    )
    skills_subparsers = skills_parser.add_subparsers(dest="skills_action", required=True)

    skills_status_cmd = skills_subparsers.add_parser(
        "status",
        help="Check whether project AI skills match the installed ShetabPy version.",
    )
    skills_status_cmd.add_argument(
        "--dir",
        default=None,
        help=f"Project-relative skills directory (default: {DEFAULT_SKILLS_DIR}).",
    )
    skills_status_cmd.add_argument(
        "--check",
        action="store_true",
        help="Exit with status 1 if skills are missing, outdated, or modified.",
    )
    skills_status_cmd.set_defaults(func=_cmd_skills_status)

    skills_update_cmd = skills_subparsers.add_parser(
        "update",
        help="Install or update versioned ShetabPy AI skills in a project.",
    )
    skills_update_cmd.add_argument(
        "--dir",
        default=None,
        help=f"Project-relative skills directory (default: {DEFAULT_SKILLS_DIR}).",
    )
    skills_update_cmd.add_argument(
        "--force",
        action="store_true",
        help="Overwrite locally modified or unmanaged skill files.",
    )
    skills_update_cmd.add_argument(
        "--check",
        action="store_true",
        help="Check if skills need updating without modifying files (exit 1 if outdated).",
    )
    skills_update_cmd.set_defaults(func=_cmd_skills_update)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Execute the `shetabpy` CLI and return a process exit code."""
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    verbose = bool(getattr(args, "verbose", False))
    handler = args.func
    try:
        return int(handler(args))
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    except ShetabError as exc:
        if verbose:
            traceback.print_exc(file=sys.stderr)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    except (OSError, ImportError) as exc:
        if verbose:
            traceback.print_exc(file=sys.stderr)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        if verbose:
            traceback.print_exc(file=sys.stderr)
        else:
            print(
                f"error: unexpected {type(exc).__name__}: {exc} "
                "(re-run with --verbose for traceback)",
                file=sys.stderr,
            )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
