"""Versioned AI agent skills scaffolding and update management for consumer projects."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from shetabpy import __version__
from shetabpy.exceptions import CLIError

DEFAULT_SKILLS_DIR = ".agents/skills"
SKILLS_MANIFEST_NAME = ".shetabpy-skills.json"
SKILLS_SCHEMA_VERSION = 1

SkillsState = Literal["missing", "outdated", "modified", "up_to_date"]
SkillsAction = Literal["installed", "updated", "up_to_date"]

VERSION_NOTES: dict[str, tuple[str, ...]] = {
    "0.1": (
        "Core raw ASGI 3.0 runtime with isolated per-instance Shetab app state and middleware.",
        (
            "Two-tier O(1) static + radix-trie routing and AST-filtered AOT compiler "
            "(`shetabpy build`)."
        ),
        "Compile-time validated DI (`Inject[T]`, `@Service`, `@Provider`, `Scope`).",
        "Strict HTTP abstractions (`Request`, `Header`, `Cookie`, `Form`, CORS, security headers).",
        "Optional `[db]` extra (`DatabaseConfig`, `SQLAlchemyDatabase`, `transaction()`, Alembic).",
        "Static TypeScript + OpenAPI 3.1 contract emission and Persistent/Ephemeral adapters.",
        "CLI scaffolding (`new`, `g module|controller|service|repository|model`, `skills update`).",
    ),
    "0.2": (
        (
            "Unified multi-mode rendering (`render='json' | 'python' | 'template' | 'react' | "
            "'ssg'`) with content-aware HTML error pages."
        ),
        (
            "Native Python HTML (`HTML`, `SafeHTML`, `escape_html`, `StreamingHTMLResponse`), "
            "`StaticMount`, and `HEAD` routing."
        ),
        (
            "Optional `[templates]` extra (`Template`, `TemplateConfig`, `JinjaTemplateEngine`, "
            "AOT precompilation via `ModuleLoader`)."
        ),
        (
            "React SSR + Vite bundling (`React`, `ReactConfig`, `NodeSSRPool`), React Router "
            "DOM + Next.js Pages file-based routing (`_layout.tsx`, `[slug]`, `[...slug]`, "
            "`[[...slug]]`, `404.tsx`)."
        ),
        (
            "Optional `[images]` extra (`ImageConfig`, `/_shetab/image`, `<Image />`, "
            "`image_tag`) and build-time SSG (`render='ssg'`, `static_paths`, "
            "`shetabpy build --ssg`)."
        ),
        (
            "Declarative annotations (`@Version`, `Query(alias=...)`, `include_in_schema`, "
            "`responses`, `@Authorize`, `@Public`, `@UseMiddleware`, `@CacheControl`, "
            "`@ResponseHeader`, `@Csrf`/`@CsrfExempt`, `@OnBoot`/`@OnShutdown`)."
        ),
        (
            "Zero-code env scaling: `@Cache` (`SHETAB_CACHE_*`, optional `[redis]`), "
            "`@RateLimit` (`SHETAB_RATE_LIMIT_*`, `Request.client_ip`), and streaming "
            "`UploadedFile` + `StorageBackend` (`SHETAB_STORAGE_*`, `[s3]` for S3/R2/MinIO)."
        ),
        (
            "Optional `[db]` `@Transactional` decorator wrapping `Inject[AsyncSession]` handlers "
            "and `@Service` async methods."
        ),
        (
            "CLI scaffolding (`shetabpy new` sample `items` module + `.env.example`, "
            "`shetabpy g module|controller|service|repository|model`, "
            "`shetabpy skills status|update`)."
        ),
    ),
    "0.3": (
        (
            "Declarative annotations (`@Version`, `Query(alias=...)`, `include_in_schema`, "
            "`responses`, `@Authorize`, `@Public`, `@UseMiddleware`, `@CacheControl`, "
            "`@ResponseHeader`, `@Csrf`/`@CsrfExempt`, `@OnBoot`/`@OnShutdown`)."
        ),
        (
            "Zero-code env scaling: `@Cache` (`SHETAB_CACHE_*`, optional `[redis]`), "
            "`@RateLimit` (`SHETAB_RATE_LIMIT_*`, `Request.client_ip`), and streaming "
            "`UploadedFile` + `StorageBackend` (`SHETAB_STORAGE_*`, `[s3]` for S3/R2/MinIO)."
        ),
        (
            "Optional `[db]` `@Transactional` decorator wrapping `Inject[AsyncSession]` handlers "
            "and `@Service` async methods."
        ),
        (
            "Hardened ASGI/HTTP/validation/lifecycle/CLI error handling (`X-Request-ID`, "
            "`FieldError` details, `Accept` JSON/HTML negotiation, `HEAD` body suppression)."
        ),
        (
            "Unified multi-mode rendering (`render='json' | 'python' | 'template' | 'react' | "
            "'ssg'`) with AOT templates, React SSR + Vite hydration, `/_shetab/image`, and SSG."
        ),
    ),
}


@dataclass(frozen=True, slots=True)
class SkillsStatus:
    """Inspection report comparing installed project AI skills against current ShetabPy."""

    state: SkillsState
    installed_version: str | None
    target_version: str
    skills_dir: Path
    missing_files: tuple[Path, ...]
    modified_files: tuple[Path, ...]


@dataclass(frozen=True, slots=True)
class SkillsUpdateResult:
    """Summary of files written or pruned during a skills install or update."""

    action: SkillsAction
    previous_version: str | None
    current_version: str
    skills_dir: Path
    written_files: tuple[Path, ...]
    removed_files: tuple[Path, ...]


def _resolve_skills_dir(cwd: Path, dir_arg: str | None = None) -> Path:
    resolved_cwd = cwd.resolve()
    raw_dir = DEFAULT_SKILLS_DIR if dir_arg is None else dir_arg.strip()
    if not raw_dir:
        raise CLIError("Skills directory --dir must not be empty.")
    rel_dir = Path(raw_dir)
    if rel_dir.is_absolute():
        raise CLIError("Skills directory --dir must be project-relative, not absolute.")
    candidate = (resolved_cwd / rel_dir).resolve()
    if not candidate.is_relative_to(resolved_cwd):
        raise CLIError("Skills directory --dir must stay inside the project root.")
    return candidate


def _sha256_text(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _version_series(version: str) -> str:
    parts = version.strip().split(".")
    if len(parts) >= 2:
        return f"{parts[0]}.{parts[1]}"
    return version.strip()


def _render_version_notes(version: str) -> str:
    series = _version_series(version)
    notes = VERSION_NOTES.get(
        series,
        (
            f"Targeting ShetabPy v{version}; inspect `shetabpy --help` and installed exports.",
            "Validate routes, DI, and AOT artifacts with `shetabpy check` and `shetabpy build`.",
        ),
    )
    return "\n".join(f"- {note}" for note in notes)


def _render_main_skill(version: str) -> str:
    notes_block = _render_version_notes(version)
    return f"""---
name: shetabpy
description: >-
  Guide for building, scaffolding, validating, and deploying applications with
  ShetabPy v{version}. Use when creating routes, controllers, services, repositories,
  models, dependency injection wiring, database sessions, or running AOT builds.
metadata:
  framework: shetabpy
  framework_version: "{version}"
  managed_by: shetabpy
---

# ShetabPy Framework Skill (v{version})

ShetabPy is an AOT-first, async-first, strictly typed Python 3.12+ web framework
built directly on raw ASGI 3.0.

## Project Layout & Discovery

- Configuration lives in `pyproject.toml` under `[tool.shetabpy]` (`scan`, `output_dir`).
- Environment variables load via `ShetabConfig` (`SHETAB_*`), `DatabaseConfig` (`SHETAB_DB_*`),
  `CacheConfig` (`SHETAB_CACHE_*`), `RateLimitConfig` (`SHETAB_RATE_LIMIT_*`), and
  `StorageConfig` (`SHETAB_STORAGE_*`).
- Every scanned package and subpackage **must** contain `__init__.py` so `pkgutil.walk_packages`
  discovers `@Controller`, `@GET`/`@POST`, `@Service`, and `@Provider` symbols.
- Feature modules follow a 4-layer structure:
  `model.py` -> `repository.py` -> `service.py` -> `controller.py`.

## Essential CLI Workflows

```bash
# Scaffold a full feature module or individual layer files
uv run shetabpy g module users
uv run shetabpy g controller orders
uv run shetabpy g service orders
uv run shetabpy g repository orders
uv run shetabpy g model orders

# Validate routes + DI graph without writing files
uv run shetabpy check

# Inspect discovered routes
uv run shetabpy routes [--json]

# Emit AOT artifacts (.shetab/compiled_app.py, manifest.json, types.ts, openapi.json)
uv run shetabpy build
uv run shetabpy generate types

# Run development auto-rebuild server or production AOT server
uv run shetabpy dev
uv run shetabpy start --workers 2

# Check or refresh `.env.example` and AI skills after upgrading ShetabPy
uv run shetabpy env status
uv run shetabpy env update
uv run shetabpy skills status
uv run shetabpy skills update
```

## Critical Invariants & Gotchas

1. **Explicit type annotations required**: All route handler parameters and return types must
   be annotated (no `*args` or `**kwargs`).
2. **Never annotate JSON/empty AOT routes with `-> None`**: Under `shetabpy build`, `-> None`
   is treated as returning a `Response` ASGI callable. Return `dict[str, bool]` (e.g.
   `{{"deleted": True}}`) or a `Response` subclass instead.
3. **Strict DI lifetimes**: Never inject a `Scope.REQUEST` dependency into a
   `Scope.APPLICATION` service (captive dependencies are rejected at build time).
4. **No host absolute paths**: CLI paths (`--output`, `--dir`, `--compiled`) and build
   artifacts must stay project-relative.
5. **Async-first**: Prefer `async def` handlers and repositories; sync handlers are offloaded
   to a worker thread.

## Framework Version Notes (v{version})

{notes_block}

## Detailed References

Load these on demand when working in a specific subsystem:

- [Routing & Dependency Injection](./references/routing-and-di.md)
- [HTTP, Middleware & Security](./references/http-and-security.md)
- [Database & Alembic](./references/database-and-alembic.md)
- [Configuration, AOT Build & Deployment](./references/config-and-deployment.md)
- [Multi-Mode Rendering & Images](./references/multi-mode-rendering.md)
- [Annotations, Caching, Rate Limiting & Storage](./references/annotations-and-scaling.md)
"""


def _render_routing_and_di_ref(version: str) -> str:
    return f"""# Routing & Dependency Injection (ShetabPy v{version})

## Decorator Routing & Controllers

- HTTP method decorators: `@GET`, `@POST`, `@PUT`, `@PATCH`, `@DELETE`, and `@route`.
- Group related endpoints with `@Controller("/prefix", tags=("tag",))` or `Router(prefix=...)`.
- Path parameters must use scalar types (`str`, `int`, `float`, `bool`, `UUID`).
- Use `@Version("v1")` or `version=` on `@Controller`, `Router`, and routes for `/v1/...`
  versioning.
- Use `include_in_schema=False` and `responses={{404: ErrorResponse}}` on route/controller/router
  kwargs.
- Request bodies use Pydantic `BaseModel` subclasses.

```python
from shetabpy import DELETE, GET, POST, PUT, Controller, Inject


@Controller("/items", tags=("items",))
class ItemController:
    def __init__(self, service: Inject[ItemService]) -> None:
        self.service = service

    @GET("/")
    async def list_items(self) -> list[ItemOut]:
        return await self.service.list_items()

    @POST("/", status_code=201)
    async def create_item(self, data: ItemCreate) -> ItemOut:
        return await self.service.create_item(data)

    @PUT("/{{item_id}}")
    async def update_item(self, item_id: int, data: ItemUpdate) -> ItemOut:
        return await self.service.update_item(item_id, data)

    @DELETE("/{{item_id}}")
    async def delete_item(self, item_id: int) -> dict[str, bool]:
        await self.service.delete_item(item_id)
        return {{"deleted": True}}
```

## Dependency Injection (`@Service`, `@Provider`, `Inject[T]`)

- Scopes: `Scope.APPLICATION` (singleton per `Shetab` instance), `Scope.REQUEST` (cached
  per HTTP request), `Scope.TRANSIENT` (new instance per resolution).
- Use `provides=ProtocolOrBase` on `@Service(...)` to bind interfaces to implementations.
- Use `@Provider(scope=Scope.REQUEST)` with `yield` (sync or async generator) for deterministic
  per-request resource cleanup.
- Raise `HTTPException(status_code, message, error_code=...)` for client/domain HTTP errors.
- In tests, override providers cleanly with `app.override(TargetType, FakeImpl)`.
"""


def _render_http_and_security_ref(version: str) -> str:
    return f"""# HTTP, Middleware & Security (ShetabPy v{version})

## Typed Parameter Bindings

- `Query(alias=...)`, `Header`, `Cookie`, `Form`, and `UploadedFile` / `File(...)` work via
  `typing.Annotated`:

```python
from typing import Annotated

from shetabpy import Cookie, Form, GET, Header, POST, Request


@GET("/whoami")
async def whoami(
    request: Request,
    x_trace: Annotated[str | None, Header()] = None,
    session_id: Annotated[str | None, Cookie()] = None,
) -> dict[str, object]:
    return {{"path": request.path, "trace": x_trace, "session": session_id}}
```

- For form submissions, bind a Pydantic `BaseModel` with `Annotated[MyForm, Form()]` or scalar
  fields with `Annotated[str, Form()]`.
- For streaming multipart uploads, bind `file: UploadedFile`, `files: list[UploadedFile]`, or
  `Annotated[UploadedFile, File(max_bytes=..., allowed_types=...)]` and save via
  `await file.save(storage)` (`storage: Inject[StorageBackend]`).

## Responses

- Return Pydantic models, `list[...]`, `dict[...]`, scalars, or explicit `Response` subclasses:
  `JSONResponse`, `PlainTextResponse`, `HTMLResponse`, `RedirectResponse`, `StreamingResponse`.

## Security Defaults & Middleware

- Pass `cors=CORSConfig(allow_origins=(...), allow_credentials=...)` and
  `security_headers=SecurityHeadersConfig()` to `Shetab(...)` — `shetabpy build` preserves them
  inside `.shetab/compiled_app.py`.
- `body_size_limit_middleware(config.max_request_body_bytes)` enforces
  `SHETAB_MAX_REQUEST_BODY_BYTES` with streaming size checks (HTTP 413 on overflow).
- Authentication & authorization: implement `AuthBackend`, attach `auth_middleware(backend)`,
  and annotate routes or `@Controller` classes with `@Authorize(scopes=...)` and `@Public`.
- Per-route/controller middleware: `@UseMiddleware(...)` or `middlewares=` kwargs.
- Traffic & CSRF protection: `@RateLimit(requests, window_seconds)`, `Request.client_ip` with
  `trusted_proxies`, and `@Csrf` / `@CsrfExempt` with `CSRFConfig`.
"""


def _render_database_and_alembic_ref(version: str) -> str:
    return f"""# Database & Alembic Integration (ShetabPy v{version})

Install the optional database extra when using SQLAlchemy async and Alembic:

```bash
uv add "shetabpy[db]"
```

## Configuration (`DatabaseConfig`, prefix: `SHETAB_DB_`)

- `SHETAB_DB_URL`: Async SQLAlchemy URL (e.g. `sqlite+aiosqlite:///./app.db` or
  `postgresql+asyncpg://user:password@localhost:5432/dbname`).
- `SHETAB_DB_USE_NULL_POOL=true`: Recommended for serverless / ephemeral deployments.
- `SHETAB_DB_AUTO_COMMIT=false`: Keep `false`; wrap writes in `async with transaction(session):`.

## Engine, Sessions & DTO Mapping

```python
from shetabpy.database import (
    DatabaseConfig,
    create_sqlalchemy_providers,
    map_model,
    map_models,
    transaction,
)

db, db_providers = create_sqlalchemy_providers(DatabaseConfig())
```

- Pass `providers=[*db_providers]` to `Shetab(...)` or expose `@Provider` functions.
- Inject `AsyncSession` (`Inject[AsyncSession]`) into repositories/services; `Scope.REQUEST` handles
  rollback on exceptions and deterministic session close.
- Wrap async route handlers or `@Service` async methods with `@Transactional` (imported from
  `shetabpy.database`) to automatically run inside `async with transaction(session):`.
- Project ORM rows to Pydantic DTOs via `map_model(OutDTO, row)` / `map_models(OutDTO, rows)`.
- Programmatic migrations: `build_alembic_config`, `render_alembic_env_template`, `upgrade_head`,
  and `downgrade` from `shetabpy.database`.
"""


def _render_config_and_deployment_ref(version: str) -> str:
    return f"""# Configuration, AOT Build & Deployment (ShetabPy v{version})

## Configuration (`ShetabConfig`, prefix: `SHETAB_`)

- Loads from environment variables and `.env` automatically (see `.env.example`):
  `SHETAB_APP_NAME`, `SHETAB_ENVIRONMENT`, `SHETAB_DEBUG`, `SHETAB_HOST`, `SHETAB_PORT`,
  `SHETAB_WORKERS`, `SHETAB_LOG_LEVEL`, `SHETAB_LOG_FORMAT`, `SHETAB_MAX_REQUEST_BODY_BYTES`,
  `SHETAB_REQUIRE_AUTH_BY_DEFAULT`, `SHETAB_TRUSTED_PROXIES`.
- Keep `.env.example` synchronized across ShetabPy upgrades with `shetabpy env status` and
  `shetabpy env update` (merges missing keys non-destructively while preserving custom entries).
- In `production`, `expose_error_details` is always `False` even if `SHETAB_DEBUG=true`.
- Structured logging (`text` or `json`) automatically redacts sensitive keys (`password`, `secret`,
  `token`, `authorization`, `cookie`, `api_key`, etc.).

## AOT Build & Runtime Execution

- `shetabpy build` emits:
  - `.shetab/compiled_app.py` (loaded via `SHETAB_COMPILED_APP`)
  - `.shetab/manifest.json`
  - `.shetab/types.ts`
  - `.shetab/openapi.json`
- Persistent workers: `shetabpy start --workers 2` uses `PersistentWorkerAdapter` + Uvicorn.
- Serverless / cold-start: `EphemeralAdapter(app)` runs the exact same compiled artifact.
- Health & graceful shutdown: use `HealthRegistry`, `create_health_router(...)` (`/healthz`,
  `/readyz`), `ShutdownController` (`shutdown_controller.middleware()` + `drain(timeout)`), and
  `@OnBoot(order=0)` / `@OnShutdown(order=0)` module-level lifecycle hooks.
"""


def _render_multi_mode_rendering_ref(version: str) -> str:
    return f"""# Multi-Mode Rendering & Image Optimization (ShetabPy v{version})

## Per-Route Render Modes

Set `render=` on `@GET`/`@POST`/`@route` (`"json"`, `"python"`, `"template"`, `"react"`,
`"ssg"`). HTML modes automatically emit auto-escaped HTML error pages for `HTTPException`
and unhandled `500` responses while preserving CORS and security headers.

## Native Python HTML (`render="python"`) & Static Mounts

- Use `HTML`, `SafeHTML`, `safe_html`, `escape_html`, `html_format`, and
  `StreamingHTMLResponse` with zero template or Node.js overhead.
- Mount static directories with `StaticMount(prefix="/static", directory="public")`,
  supporting `ETag` / `304`, `Cache-Control`, MIME resolution, and `HEAD` dispatch.

## Jinja2 Templates (`render="template"`, `[templates]` extra)

- Install `shetabpy[templates]` and configure `TemplateConfig(...)` on `Shetab(...)`.
- Return `Template("page.html", {{"title": "Home"}})`. Dev mode uses `auto_reload`;
  `shetabpy build` precompiles templates into `.shetab/templates/` (`ModuleLoader`).

## React SSR & File-Based Routing (`render="react"`)

- Configure `ReactConfig(...)` on `Shetab(...)` and return `React("Dashboard", props={{...}})`.
- `ViteBundler` emits hashed client/SSR bundles into `.shetab/assets/` and `.shetab/ssr/`;
  `NodeSSRPool` runs persistent stdio JSON-RPC workers via `LifecycleManager`.
- Props serialize safely into `<script type="application/json" id="__shetab_props__">`.
- File-based routing (with `react-router-dom`) supports `index`, `[slug]`, `[...slug]`,
  `[[...slug]]`, `_layout.tsx`, and `404.tsx`.

## Image Optimization (`[images]` extra) & SSG (`render="ssg"`)

- Configure `ImageConfig(...)` to expose `/_shetab/image` with Pillow AVIF/WebP `Accept`
  negotiation, disk caching, single-flight coalescing, and remote/SVG guards.
- Use `<Image />` (`shetabpy/image`) in React or `image_tag` / `build_image_url` /
  `build_image_srcset` in Python and Jinja2 templates.
- For SSG, use `@GET("/blog/{{slug}}", render="ssg", static_paths=get_slugs)` and run
  `shetabpy build` (or `--no-ssg`) to emit `.shetab/static/` for O(1) static dispatch.
"""


def _render_annotations_and_scaling_ref(version: str) -> str:
    return f"""# Annotations, Caching, Rate Limiting & Storage (ShetabPy v{version})

## Declarative Route & Controller Annotations

- `@Version("v1")` / `version=`, `include_in_schema=`, `responses={{...}}`, `Query(alias=...)`.
- `@Authorize(scopes=...)` / `@Public` (auto-generates OpenAPI `securitySchemes` + `security`).
- `@UseMiddleware(...)` and `middlewares=` (composed once at compile time).
- `@CacheControl(...)` (validated RFC 9111 directives) and stackable `@ResponseHeader(k, v)`.
- `@OnBoot(order=0)` / `@OnShutdown(order=0)` (auto-discovered deterministic lifecycle hooks).

## Zero-Code Env Scaling (`VPS -> Kubernetes / S3 / R2`)

- **Server Cache (`@Cache`, `SHETAB_CACHE_*`):** Defaults to `filesystem` (atomic, 2-level sharded,
  bounded LRU); switch via `.env` to `memory`, `redis` (`shetabpy[redis]`), `noop`, or
  `pkg.mod:factory`. Inject via `Inject[CacheBackend]`.
- **Rate Limiting (`@RateLimit`, `SHETAB_RATE_LIMIT_*`):** Defaults to `cache` (isolated
  `shetab:rl:` prefix); switch to `memory`, `filesystem`, `redis`, `noop`, or
  `SHETAB_RATE_LIMIT_ENABLED=false`. Uses `Request.client_ip` with explicit `trusted_proxies`.
- **File Storage (`UploadedFile`, `SHETAB_STORAGE_*`):** Defaults to `filesystem` (atomic,
  path-traversal proof); switch via `.env` to `memory`, `s3` (`shetabpy[s3]` for AWS S3,
  Cloudflare R2, MinIO, IRSA), or `pkg.mod:factory`. Inject via `Inject[StorageBackend]`.
"""


def build_skill_files(version: str = __version__) -> dict[str, str]:
    """Build all versioned ShetabPy skill files keyed by relative path under skills_dir."""
    return {
        "shetabpy/SKILL.md": _render_main_skill(version),
        "shetabpy/references/routing-and-di.md": _render_routing_and_di_ref(version),
        "shetabpy/references/http-and-security.md": _render_http_and_security_ref(version),
        "shetabpy/references/database-and-alembic.md": _render_database_and_alembic_ref(version),
        "shetabpy/references/config-and-deployment.md": _render_config_and_deployment_ref(version),
        "shetabpy/references/multi-mode-rendering.md": _render_multi_mode_rendering_ref(version),
        "shetabpy/references/annotations-and-scaling.md": _render_annotations_and_scaling_ref(
            version
        ),
    }


def _load_manifest(manifest_path: Path) -> tuple[str | None, dict[str, str]] | None:
    if not manifest_path.is_file():
        return None
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CLIError(
            f"Failed to read skills manifest {manifest_path.as_posix()!r}: {exc}"
        ) from exc

    if not isinstance(raw, dict):
        raise CLIError(f"Invalid skills manifest {manifest_path.as_posix()!r}: expected object.")
    data = cast("dict[str, object]", raw)
    if data.get("managed_by") != "shetabpy" or not isinstance(data.get("schema_version"), int):
        raise CLIError(
            f"Invalid skills manifest {manifest_path.as_posix()!r}: unrecognized metadata."
        )

    raw_version = data.get("shetabpy_version")
    installed_version = raw_version if isinstance(raw_version, str) and raw_version else None
    raw_files = data.get("files")
    if not isinstance(raw_files, dict):
        raise CLIError(
            f"Invalid skills manifest {manifest_path.as_posix()!r}: 'files' must be an object."
        )

    files: dict[str, str] = {}
    for rel_key, digest in cast("dict[object, object]", raw_files).items():
        if not isinstance(rel_key, str) or not isinstance(digest, str):
            raise CLIError(f"Invalid entry in skills manifest {manifest_path.as_posix()!r}.")
        rel_path = Path(rel_key)
        if rel_path.is_absolute() or ".." in rel_path.parts or not rel_key.strip():
            raise CLIError(f"Unsafe relative path {rel_key!r} in skills manifest.")
        files[rel_key] = digest
    return (installed_version, files)


def _prune_empty_parents(start_dir: Path, stop_dir: Path) -> None:
    current = start_dir
    while current != stop_dir and current.is_dir():
        if any(current.iterdir()):
            break
        current.rmdir()
        current = current.parent


def inspect_skills_status(
    cwd: Path | None = None,
    *,
    dir_arg: str | None = None,
    target_version: str = __version__,
) -> SkillsStatus:
    """Inspect whether ShetabPy AI skills are missing, outdated, locally modified, or current."""
    resolved_cwd = (cwd if cwd is not None else Path.cwd()).resolve()
    skills_dir = _resolve_skills_dir(resolved_cwd, dir_arg)
    manifest_path = skills_dir / SKILLS_MANIFEST_NAME

    expected_files = build_skill_files(target_version)
    expected_hashes = {rel: _sha256_text(content) for rel, content in expected_files.items()}
    manifest = _load_manifest(manifest_path)

    if manifest is None:
        missing = tuple(
            sorted(
                (skills_dir / rel).relative_to(resolved_cwd)
                for rel in expected_files
                if not (skills_dir / rel).is_file()
            )
        )
        return SkillsStatus(
            state="missing",
            installed_version=None,
            target_version=target_version,
            skills_dir=skills_dir.relative_to(resolved_cwd),
            missing_files=missing,
            modified_files=(),
        )

    installed_version, recorded_hashes = manifest
    missing_list: list[Path] = []
    modified_list: list[Path] = []
    for rel, recorded_hash in sorted(recorded_hashes.items()):
        file_path = skills_dir / rel
        if not file_path.is_file():
            missing_list.append(file_path.relative_to(resolved_cwd))
        elif _sha256_file(file_path) != recorded_hash:
            modified_list.append(file_path.relative_to(resolved_cwd))

    state: SkillsState
    if missing_list:
        state = "missing"
    elif modified_list:
        state = "modified"
    elif installed_version != target_version or recorded_hashes != expected_hashes:
        state = "outdated"
    else:
        state = "up_to_date"

    return SkillsStatus(
        state=state,
        installed_version=installed_version,
        target_version=target_version,
        skills_dir=skills_dir.relative_to(resolved_cwd),
        missing_files=tuple(missing_list),
        modified_files=tuple(modified_list),
    )


def install_or_update_skills(
    cwd: Path | None = None,
    *,
    dir_arg: str | None = None,
    force: bool = False,
    target_version: str = __version__,
) -> SkillsUpdateResult:
    """Install or update managed ShetabPy AI skills without touching user custom skills."""
    resolved_cwd = (cwd if cwd is not None else Path.cwd()).resolve()
    skills_dir = _resolve_skills_dir(resolved_cwd, dir_arg)
    manifest_path = skills_dir / SKILLS_MANIFEST_NAME

    status = inspect_skills_status(
        resolved_cwd,
        dir_arg=dir_arg,
        target_version=target_version,
    )
    if status.state == "up_to_date" and not force:
        return SkillsUpdateResult(
            action="up_to_date",
            previous_version=status.installed_version,
            current_version=target_version,
            skills_dir=status.skills_dir,
            written_files=(),
            removed_files=(),
        )

    manifest = _load_manifest(manifest_path)
    expected_files = build_skill_files(target_version)

    if not force:
        if status.modified_files:
            modified_str = ", ".join(p.as_posix() for p in status.modified_files)
            raise CLIError(
                f"Refusing to overwrite locally modified skill file(s): {modified_str}. "
                "Pass --force to overwrite."
            )
        if manifest is None:
            existing_unmanaged = [
                (skills_dir / rel).relative_to(resolved_cwd)
                for rel in sorted(expected_files)
                if (skills_dir / rel).exists()
            ]
            if existing_unmanaged:
                existing_str = ", ".join(p.as_posix() for p in existing_unmanaged)
                raise CLIError(
                    f"Unmanaged skill file(s) already exist: {existing_str}. "
                    "Pass --force to adopt and overwrite."
                )

    removed: list[Path] = []
    if manifest is not None:
        _, previous_hashes = manifest
        for old_rel in sorted(previous_hashes):
            if old_rel not in expected_files:
                old_path = skills_dir / old_rel
                if old_path.is_file():
                    old_path.unlink()
                    removed.append(old_path.relative_to(resolved_cwd))
                    _prune_empty_parents(old_path.parent, skills_dir)

    written: list[Path] = []
    expected_hashes: dict[str, str] = {}
    for rel in sorted(expected_files):
        content = expected_files[rel]
        dest = skills_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content.encode("utf-8"))
        written.append(dest.relative_to(resolved_cwd))
        expected_hashes[rel] = _sha256_text(content)

    manifest_payload = {
        "schema_version": SKILLS_SCHEMA_VERSION,
        "managed_by": "shetabpy",
        "shetabpy_version": target_version,
        "files": expected_hashes,
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_bytes((json.dumps(manifest_payload, indent=2) + "\n").encode("utf-8"))
    written.append(manifest_path.relative_to(resolved_cwd))

    action: SkillsAction = "installed" if status.installed_version is None else "updated"
    return SkillsUpdateResult(
        action=action,
        previous_version=status.installed_version,
        current_version=target_version,
        skills_dir=status.skills_dir,
        written_files=tuple(written),
        removed_files=tuple(removed),
    )
