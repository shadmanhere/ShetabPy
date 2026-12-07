# ShetabPy

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**An AOT-first, async-first, strictly typed Python web framework built directly on raw ASGI 3.0.**

ShetabPy is an open-source Python framework by Desi Script, inspired by the developer experience of [Shetab](https://www.desiscript.com/shetab) and the build-time augmentation philosophy of [Quarkus](https://quarkus.io/).

**Do more at build time. Keep runtime lean. Scale without rewriting.**

> **Status: v0.3 — Declarative Annotations, Zero-Code Env Scaling & MIT License**
> Core ASGI 3.0 engine, AOT route & DI compilation (`shetabpy build`), dev watcher (`shetabpy dev`), strict middleware & security defaults, SQLAlchemy async + Alembic integration, TypeScript & OpenAPI 3.1 contract generation, persistent/ephemeral deployment adapters, **Declarative Annotations** (`@Version`, `@Authorize`, `@Cache`, `@RateLimit`, `@Csrf`, `@Transactional`, `@OnBoot`/`@OnShutdown`, streaming `UploadedFile` + `StorageBackend`), and **Multi-Mode Rendering** (Native Python HTML, Precompiled Jinja2 Templates, React SSR + Vite Hydration, and Static Site Generation) are implemented and tested (see [docs/annotations.md](docs/annotations.md), [docs/rendering.md](docs/rendering.md), and [Roadmap](#roadmap)).

---

## Key Features

- **Raw ASGI 3.0 Core (`No Starlette Runtime Dependency`):** Pure ASGI dispatch with a zero-buffering precomputed middleware pipeline, FIFO startup / LIFO shutdown lifecycle management, and `ContextVar`-isolated per-request metadata (`RequestContext`).
- **Two-Pass AOT Compiler (`shetabpy build`):**
  - Static AST pre-filtering skips unrelated modules during scanning.
  - Emits standalone, strictly typed `.shetab/compiled_app.py`, `.shetab/manifest.json`, `.shetab/types.ts`, and `.shetab/openapi.json` artifacts.
  - Preserves app-level `CORSConfig`, `SecurityHeadersConfig`, and custom middlewares automatically.
  - Two-tier matcher: `O(1)` static path lookup + compact segment radix trie with automatic `405 Allow` headers.
- **Compile-Time Validated Dependency Injection:**
  - PEP 695 `Inject[T]` typing marker with `@Service` and `@Provider` decorators (`APPLICATION`, `REQUEST`, and `TRANSIENT` scopes).
  - Build-time detection of missing providers, duplicates, dependency cycles, and direct/transitive captive dependencies (`APPLICATION -> REQUEST`).
  - AOT inlining of non-generator DI subgraphs directly into compiled route handlers (with automatic fallback to `RequestScope` for test `app.override()` and generator teardown).
- **Explicit Security & HTTP Abstractions:**
  - Lightweight `Request` (including trusted-proxy `Request.client_ip`), `JSONResponse`, `PlainTextResponse`, `HTMLResponse`, `RedirectResponse`, and `StreamingResponse` (including async & sync generators).
  - Typed `Query(alias=...)`, `Header`, `Cookie`, `Form`, and streaming `UploadedFile` / `File(...)` parameter bindings, strict `CORSConfig`, defensive `SecurityHeadersConfig`, streaming `body_size_limit_middleware`, `@Csrf` / `@CsrfExempt`, `@RateLimit`, and `AuthBackend` / `@Authorize` / `@Public`.
- **Declarative Annotations & Zero-Code Env Scaling ([Guide](docs/annotations.md)):**
  - API versioning (`@Version` / `version=`), `include_in_schema=`, `responses=`, `@UseMiddleware`, pre-encoded HTTP `@CacheControl` and `@ResponseHeader`, plus `@OnBoot` / `@OnShutdown` lifecycle hooks—all compiled with full AOT parity.
  - Env-switchable server-side `@Cache` (`SHETAB_CACHE_BACKEND=filesystem|memory|redis|noop`), `@RateLimit` (`SHETAB_RATE_LIMIT_*`), and `StorageBackend` (`SHETAB_STORAGE_BACKEND=filesystem|memory|s3`) scaling cleanly from a single VPS to Kubernetes, Redis (`[redis]`), AWS S3, Cloudflare R2, or MinIO (`[s3]`).
- **Async Database & Migrations (Optional `[db]` Extra):**
  - Explicit `DatabaseConfig`, `SQLAlchemyDatabase` engine/session lifecycle with `NullPool` support for ephemeral/SQLite workloads, `create_sqlalchemy_providers`, `transaction()` savepoint context manager, `@Transactional` decorator, and programmatic Alembic helpers.
- **TypeScript & Static OpenAPI 3.1 Generation:**
  - Generates TypeScript interfaces, enums, union/literal types, and typed `ApiRoutes` contracts plus static OpenAPI 3.1 JSON (including `text/html` route schemas) at build time with no runtime endpoint overhead.
- **Unified Multi-Mode Rendering ([Guide](docs/rendering.md)):**
  - Choose `render="json" | "python" | "template" | "react" | "ssg"` per route inside a single `Shetab` application sharing DI, middleware, auth, security headers, and async SQLAlchemy sessions, with automatic content-aware HTML error pages and `HEAD` / `StaticMount` support.
  - **Native Python HTML (`render="python"`):** `HTML`, `SafeHTML`, `safe_html`, `escape_html`, `html_format`, and `StreamingHTMLResponse` with zero template or Node.js overhead.
  - **Jinja2 Templates (`render="template"`, optional `[templates]` extra):** Dev-mode `auto_reload` and AOT precompilation into `.shetab/templates/` (`jinja2.ModuleLoader`).
  - **React SSR, React Router DOM & File-Based Routing (`render="react"`):** Dual Vite client + SSR bundling, safe `<script id="__shetab_props__">` JSON hydration, Next.js Pages Router conventions (`index`, `[slug]`, `[...slug]`, `[[...slug]]`, `_layout.tsx`, `404.tsx`) via React Router DOM, React Error Boundaries, and persistent isolated `NodeSSRPool` workers.
  - **Next.js-Style Image Optimization (`[images]` extra):** `/_shetab/image` Pillow endpoint with `Accept` AVIF/WebP negotiation, disk caching, single-flight concurrency, SSRF/SVG guards, React `<Image />` (`shetabpy/image`), and Python/Jinja2 `image_tag` helpers.
  - **Static Site Generation (`render="ssg"`):** Build-time pre-rendering across static and DI-injected `static_paths` (`shetabpy build --ssg`), served via O(1) static dispatch at runtime.
- **Dual Execution Model (`Persistent` & `Ephemeral`):**
  - Run the exact same compiled artifact under multi-worker Uvicorn (`shetabpy start --workers 2`) with `/healthz` & `/readyz` probes and graceful request draining (`ShutdownController`), or inside cold-start serverless handlers (`EphemeralAdapter`).

---

## Quickstart (Using ShetabPy in Your App)

ShetabPy targets **Python 3.12+** and uses [`uv`](https://docs.astral.sh/uv/) (plus `git` while pre-PyPI).

### Install Standalone `shetabpy` CLI

**Windows (PowerShell):**
```powershell
irm https://github.com/shadmanhere/ShetabPy/releases/latest/download/install.ps1 | iex
```

**macOS / Linux:**
```bash
curl -fsSL https://github.com/shadmanhere/ShetabPy/releases/latest/download/install.sh | sh
```

Or download `shetabpy-windows-x86_64.exe` / `shetabpy-<version>-setup.exe` directly from the [GitHub Releases](https://github.com/shadmanhere/ShetabPy/releases) page. When run inside a project with `.venv`, project-scoped commands (`build`, `dev`, `start`, `check`, `routes`, `generate types`) automatically delegate to `.venv` so your app dependencies resolve cleanly.

### Scaffold a New Project (No Repo Clone Needed)

```bash
uvx --from "git+https://github.com/shadmanhere/ShetabPy.git" shetabpy new my-api
cd my-api
```

Add GitHub as the package source in `my-api/pyproject.toml` (until `shetabpy` is published on PyPI):

```toml
[project]
dependencies = ["shetabpy"]

[tool.uv.sources]
shetabpy = { git = "https://github.com/shadmanhere/ShetabPy.git", branch = "main" }
# Or pin a release tag:
# shetabpy = { git = "https://github.com/shadmanhere/ShetabPy.git", tag = "v0.3.0" }
```

Then install, develop, build, and run:

```bash
uv sync

# Run development server (auto-rebuilds .shetab/compiled_app.py on source edits)
uv run shetabpy dev

# Validate & build production AOT artifacts
uv run shetabpy check
uv run shetabpy build
uv run shetabpy start --workers 2
```

### Add to an Existing `uv` Project

```bash
uv add "git+https://github.com/shadmanhere/ShetabPy.git"

# Optional SQLAlchemy async + Alembic database helpers
uv add "shetabpy[db] @ git+https://github.com/shadmanhere/ShetabPy.git@main"
# Optional extras: [db], [redis], [s3], [templates], [images]
```

### Updating & Migrating to PyPI Later

`uv` locks the exact Git commit in `uv.lock`. To pull newer commits from `main`:

```bash
uv sync --upgrade-package shetabpy
uv run shetabpy env update
uv run shetabpy skills update
```

Once published to PyPI, remove the `shetabpy = { git = ... }` line from `[tool.uv.sources]`, keep `"shetabpy>=0.3.0"` in `dependencies`, and run `uv sync` — no application code changes are required.

---

## Examples

### 1. Routing, Validation & Compile-Time DI

```python
from __future__ import annotations

from pydantic import BaseModel

from shetabpy import (
    GET,
    POST,
    Controller,
    Inject,
    Scope,
    Service,
    Shetab,
    ShetabConfig,
)


class ItemIn(BaseModel):
    name: str
    qty: int


class ItemOut(BaseModel):
    id: int
    name: str
    app_name: str


@Service(scope=Scope.APPLICATION)
class AppInfo:
    def __init__(self, config: Inject[ShetabConfig]) -> None:
        self.name = config.app_name


@Controller("/items")
class ItemController:
    def __init__(self, info: Inject[AppInfo]) -> None:
        self.info = info

    @POST("/", status_code=201)
    async def create(self, payload: ItemIn) -> ItemOut:
        return ItemOut(id=1, name=payload.name, app_name=self.info.name)

    @GET("/{item_id}")
    async def get_one(self, item_id: int, verbose: bool = False) -> dict[str, object]:
        return {"id": item_id, "verbose": verbose, "app": self.info.name}


app = Shetab(config=ShetabConfig(app_name="InventoryAPI"))
```

### 2. HTTP Bindings, CORS & Defensive Security Headers

```python
from typing import Annotated

from shetabpy import (
    GET,
    CORSConfig,
    Header,
    Request,
    SecurityHeadersConfig,
    Shetab,
)


@GET("/inspect")
async def inspect(
    request: Request,
    x_trace: Annotated[str | None, Header()] = None,
) -> dict[str, object]:
    return {"method": request.method, "path": request.path, "trace": x_trace}


app = Shetab(
    cors=CORSConfig(allow_origins=("https://app.example.com",), allow_credentials=True),
    security_headers=SecurityHeadersConfig(),
)
```

When you run `uv run shetabpy build --scan <module>`, the configured `CORSConfig`, `SecurityHeadersConfig`, and custom middlewares are automatically preserved inside `.shetab/compiled_app.py`.

### 3. Production Health Checks & Ephemeral Adapter

See the runnable examples included in the repository:

| Example | Purpose |
|---|---|
| [examples/minimal_app.py](examples/minimal_app.py) | Minimal single-route ASGI application |
| [examples/routing_app.py](examples/routing_app.py) | `@GET`, `@POST`, `@Controller`, `Router`, and Pydantic schemas |
| [examples/di_app.py](examples/di_app.py) | `APPLICATION`, `REQUEST`, and `TRANSIENT` DI with generator teardown |
| [examples/http_security_app.py](examples/http_security_app.py) | `Request`, `Header`, `Cookie`, `Form`, `StreamingResponse`, CORS & security headers |
| [examples/database_app.py](examples/database_app.py) | Async SQLAlchemy + `transaction()` + DI integration |
| [examples/annotations_app.py](examples/annotations_app.py) | `@Version`, `@Authorize`/`@Public`, `@Cache`, `@CacheControl`, `@RateLimit`, `@Csrf`, `UploadedFile` + `StorageBackend`, `@Transactional`, `@OnBoot`/`@OnShutdown` |
| [examples/multi_mode_app/app.py](examples/multi_mode_app/app.py) | Combined Python HTML, Jinja2, SSG, React SSR + Router + `<Image />`, `/_shetab/image`, and JSON API |
| [examples/production_app.py](examples/production_app.py) | `HealthRegistry` (`/healthz`, `/readyz`), `ShutdownController`, JSON logs, DI |
| [examples/docker/Dockerfile](examples/docker/Dockerfile) | Multi-stage `uv` container building `.shetab/compiled_app.py` |
| [examples/docker/docker-compose.yml](examples/docker/docker-compose.yml) | Containerized 2-worker production compose configuration |

---

## CLI Reference (`shetabpy`)

Scan modules and output directory can also be configured in `pyproject.toml`:

```toml
[tool.shetabpy]
scan = ["my_app"]
output_dir = ".shetab"
```

| Command | Description |
|---|---|
| `shetabpy new <name>` | Scaffold a new project configured for `uv` and AOT builds |
| `shetabpy generate module <name>` (`g mod`) | Scaffold a feature module (`model.py`, `repository.py`, `service.py`, `controller.py`) |
| `shetabpy generate controller\|service\|repository\|model <name>` | Scaffold an individual layer file (short aliases: `g ctrl`, `svc`, `repo`) |
| `shetabpy env status [--check]` | Check whether `.env.example` includes all current ShetabPy configuration keys |
| `shetabpy env update [--check] [--force]` | Non-destructively add missing ShetabPy keys to `.env.example` (preserving custom keys/values) |
| `shetabpy skills status` | Check installed AI skill version vs. current ShetabPy version |
| `shetabpy skills update [--check] [--force]` | Install or upgrade versioned AI skills in `.agents/skills/` |
| `shetabpy check --scan <mod>` | Validate routes, signatures, conflicts, and the DI graph without writing files |
| `shetabpy routes --scan <mod> [--json]` | Display discovered routes, render modes, and handler targets |
| `shetabpy generate types --scan <mod>` | Emit `.shetab/types.ts` and `.shetab/openapi.json` |
| `shetabpy build --scan <mod> [--no-ssg]` | Emit `.shetab/compiled_app.py`, `manifest.json`, precompiled templates, Vite SSR/client assets, SSG HTML, `types.ts`, and `openapi.json` |
| `shetabpy dev --scan <mod>` | Watch source `.py` and template files, rebuild AOT artifacts on change, and reload Uvicorn |
| `shetabpy start [--workers N]` | Serve `.shetab/compiled_app.py` (persistent Uvicorn workers or `--mode ephemeral`) |

---

## Benchmarks

Reproducible in-process ASGI microbenchmarks comparing minimal raw ASGI, Starlette `1.10.0`, FastAPI `0.165.1`, ShetabPy in-memory, and ShetabPy AOT compiled dispatch (`benchmarks/bench_asgi.py`).

Run locally:

```bash
uv sync --group bench
uv run --group bench python benchmarks/bench_asgi.py --iterations 2000
```

Measured results (`2000` iterations + `150` warmup per scenario, Python 3.14.6 on Windows, in-process single-worker ASGI loop without TCP socket or database I/O):

- Compilation timings: `in-memory = 3.58ms`, `aot-build = 20.19ms`

| Scenario | Target | Throughput (req/s) | P50 (us) | P95 (us) | P99 (us) |
|---|---|---:|---:|---:|---:|
| `GET /static` | `minimal-asgi` | 774,053.8 | 1.2 | 1.3 | 1.6 |
| `GET /static` | `shetabpy-aot` | **218,416.9** | **4.4** | **4.7** | **5.9** |
| `GET /static` | `shetabpy-inmem` | 202,998.3 | 4.7 | 5.3 | 8.5 |
| `GET /static` | `starlette` | 88,299.1 | 11.0 | 11.7 | 14.7 |
| `GET /static` | `fastapi` | 18,874.8 | 50.0 | 67.9 | 104.9 |
| `GET /items/42` | `minimal-asgi` | 326,583.9 | 3.0 | 3.1 | 3.2 |
| `GET /items/42` | `shetabpy-aot` | **121,189.4** | **8.0** | **8.7** | **9.9** |
| `GET /items/42` | `shetabpy-inmem` | 109,061.4 | 8.9 | 9.7 | 10.9 |
| `GET /items/42` | `starlette` | 54,161.4 | 17.7 | 19.9 | 34.8 |
| `GET /items/42` | `fastapi` | 13,926.2 | 68.9 | 84.7 | 120.3 |
| `POST /submit` | `minimal-asgi` | 261,045.5 | 3.6 | 4.0 | 5.9 |
| `POST /submit` | `shetabpy-aot` | **135,617.1** | **7.2** | **7.5** | **9.1** |
| `POST /submit` | `shetabpy-inmem` | 125,673.1 | 7.7 | 8.2 | 9.8 |
| `POST /submit` | `starlette` | 66,366.5 | 14.7 | 15.9 | 18.4 |
| `POST /submit` | `fastapi` | 14,332.6 | 67.0 | 76.5 | 119.1 |
| `GET /di` | `minimal-asgi` | 324,976.0 | 3.0 | 3.1 | 3.1 |
| `GET /di` | `shetabpy-aot` | **197,260.1** | **4.9** | **5.0** | **5.1** |
| `GET /di` | `shetabpy-inmem` | 123,543.7 | 7.8 | 8.3 | 13.8 |
| `GET /di` | `starlette` | 76,203.2 | 11.9 | 20.2 | 31.7 |
| `GET /di` | `fastapi` | 13,527.4 | 71.3 | 80.1 | 123.1 |

> *Note:* In-process ASGI benchmarks isolate pure framework routing, DI resolution, request/response handling, and Pydantic validation overhead. End-to-end network throughput also depends on HTTP server parsing, TLS, network latency, and downstream database I/O.

For multi-mode HTML/SSR/SSG rendering measurements (`JSON`, `Native Python HTML`, `Precompiled Jinja2`, `Static SSG HTML`, and `React SSR`), run [`benchmarks/bench_rendering.py`](benchmarks/bench_rendering.py) (`uv run python benchmarks/bench_rendering.py --iterations 500`) — see [docs/rendering.md](docs/rendering.md#9-benchmarks) for the recorded table.

---

## Contributing & Local Development

If you are working on ShetabPy itself, running the built-in examples, or testing an app against local framework changes:

```bash
git clone https://github.com/shadmanhere/ShetabPy.git
cd ShetabPy
uv sync

# Validate, build, and run one of the repository examples
uv run shetabpy check --scan examples.production_app
uv run shetabpy build --scan examples.production_app
uv run shetabpy start --workers 2
```

### Local Editable Project Testing

Running `shetabpy new` from inside the `ShetabPy` checkout automatically writes `[tool.uv.sources]` with `path = ".."` and `editable = true` into the scaffolded `pyproject.toml`:

```bash
uv run shetabpy new my-api
cd my-api
uv sync
```

If you scaffold outside the repository while developing locally, pass a relative path:

```bash
shetabpy new my-api --shetabpy-path ../ShetabPy
```

### Verification Checks

```bash
uv run ruff format --check src tests examples benchmarks
uv run ruff check src tests examples benchmarks
uv run pyright
uv run pytest -v
```

See [docs/architecture-assessment.md](docs/architecture-assessment.md) for architecture decisions and clean-layering invariants enforced by [tests/architecture/test_architecture.py](tests/architecture/test_architecture.py).

---

## Roadmap

**Implemented:**
- Core ASGI 3.0 runtime, lifecycle hooks, structured logging with secret redaction
- Two-tier O(1) + radix routing & AST-filtered AOT compiler (`shetabpy build`, `dev`, `start`, `new`)
- Compile-time DI validation & AOT DI graph inlining
- CORS, security headers, streaming body limits, auth hooks
- SQLAlchemy async + Alembic integration
- TypeScript definitions & static OpenAPI 3.1 schema generation
- Unified Multi-Mode Rendering: Native Python HTML (`SafeHTML`), Jinja2 AOT templates (`ModuleLoader`), React SSR + Vite client hydration (`NodeSSRPool`), React Router DOM + Next.js Pages file-based routing, Next.js-style image optimization (`/_shetab/image` + `<Image />`), Static Site Generation (`render="ssg"`), `StaticMount`, and HTML error pages ([docs/rendering.md](docs/rendering.md))

**Planned:**
- Incremental Static Regeneration (ISR) / on-demand SSG revalidation
- WebSocket & Server-Sent Events routing primitives
- Dedicated CGI / cloud-provider serverless wrapper packages

---

## License

ShetabPy is licensed under the [MIT License](LICENSE).

---

**ShetabPy — Python web development, reimagined around AOT.**
