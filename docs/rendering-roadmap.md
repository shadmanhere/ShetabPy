# Multi-Mode Rendering Architecture Roadmap

**Branch:** `feat/multi-mode-rendering`  
**Goal:** Make Native Python HTML, AOT-precompiled Jinja2 Templates, and React SSR/SSG first-class, per-route rendering modes inside a single `Shetab` application — preserving raw ASGI 3.0 speed, strict Pyright typing, zero global mutable state, and optional dependencies.

---

## 1. Locked-In Architectural Decisions

| Topic | Decision |
|---|---|
| **Decorator & Controller API** | Keep ShetabPy's uppercase decorators (`@GET`, `@POST`, `@PUT`, `@PATCH`, `@DELETE`, `@route` in `src/shetabpy/routing/decorators.py`) and `@Controller(...)`. Add an optional `render: RenderMode | None = None` parameter (`"json"`, `"python"`, `"template"`, `"react"`, `"ssg"`). |
| **Default `render` Mode** | When `render=None` (omitted), preserve existing behavior (JSON serialization + `Response` passthrough) so 100% of existing API routes remain backward compatible. |
| **Public Rendering Primitives** | `SafeHTML` + `escape_html()` + `HTML(...)` (ergonomic wrapper/subclass over existing `HTMLResponse` in `src/shetabpy/http/response.py`, plus `StreamingHTMLResponse`), `Template(name, context=...)`, and `React(component, props=...)`. |
| **HTML Error Pages** | Whenever a matched route uses a rendering mode (`"python"`, `"template"`, `"react"`, `"ssg"`), `HTTPException` and unhandled `500` errors return a clean, auto-escaped HTML error page (`text/html; charset=utf-8`) instead of a JSON error envelope. Respects `ShetabConfig.expose_error_details`, preserves `CORSConfig` and `SecurityHeadersConfig` headers, and yields to custom `@app.exception_handler(...)` overrides. Default / `"json"` routes keep the existing `serialize_error(...)` JSON envelope. |
| **Instance Isolation** | Rendering configuration and engine registries live on `Shetab` (instance-scoped and wired into `.shetab/compiled_app.py`), never in module-level singletons — preserving `tests/architecture/test_architecture.py` invariants. |
| **Optional Dependencies** | Core `dependencies` in `pyproject.toml` stay minimal (`pydantic`, `pydantic-settings`, `uvicorn`). Add optional extras: `templates = ["jinja2>=3.1,<4", "markupsafe>=3.0,<4"]`. React builds and SSR use Node.js + Vite invoked only when React/SSG routes exist. |
| **React Bundler & Dev Toolchain** | Use **Vite** (`vite build` with `manifest: true` for hashed client hydration assets/CSS and `vite build --ssr` for the server bundle) behind a clean `FrontendBundler` / `ViteBundler` adapter in `src/shetabpy/rendering/react/bundler.py`, integrated with `shetabpy dev`. |
| **Python–Node SSR IPC** | Use a **persistent Node.js worker pool over stdio newline-delimited JSON-RPC** tied to `LifecycleManager` (`on_startup` / `on_shutdown`) for cross-platform Windows + POSIX reliability without opening extra TCP ports or Unix domain sockets. |
| **Hydration Scope** | **MPA per-page hydration** in v1 (server renders full HTML + `<script type="application/json" id="__shetab_props__">` with `<`, `>`, `&`, `\u2028`, `\u2029` escaping, compatible with strict CSP). |
| **TypeScript & OpenAPI** | `"json"` (and default API routes) remain in `ApiRoutes` / OpenAPI JSON schemas; HTML/Template/React/SSG routes emit `text/html` media types in `.shetab/openapi.json` (and typed page prop interfaces in `.shetab/types.ts` for React routes where annotated). |
| **Explicit Non-Goals (Deferred)** | Session stores, CSRF middleware, HTTP response caching layers, full SPA client-side router, and ISR revalidation runtime. All rendering modes compose with ShetabPy's existing middleware pipeline, cookies, DI, auth, and database layers so future extensions plug in cleanly. |

---

## 2. Target Module Layout

```text
src/shetabpy/
├── rendering/
│   ├── __init__.py          # Public exports: RenderMode, SafeHTML, HTML, Template, React, RenderingConfig
│   ├── types.py             # RenderMode, RenderResult, RenderEngine protocol, RenderingConfig
│   ├── registry.py          # Instance-scoped RenderRegistry (compile-time mode -> engine binding)
│   ├── html.py              # SafeHTML, escape_html, HTML(), StreamingHTMLResponse, HTML error page helper
│   ├── static.py            # Secure static file ASGI responder (ETag, Cache-Control, MIME, HEAD, traversal guard)
│   ├── templates/
│   │   ├── __init__.py
│   │   ├── engine.py        # Jinja2 TemplateEngine (dev reload + prod ModuleLoader precompiled cache)
│   │   └── compiler.py      # Build-time template discovery, validation & compile_templates() -> .shetab/templates/
│   └── react/
│       ├── __init__.py
│       ├── manifest.py      # Vite asset manifest schema & loader (.shetab/assets/.vite/manifest.json)
│       ├── bundler.py       # FrontendBundler protocol + ViteBundler (client + SSR builds, dev watcher hook)
│       ├── runtime.py       # Persistent Node.js stdio JSON-RPC worker pool tied to LifecycleManager
│       ├── renderer.py      # ReactRenderer (SSR HTML shell, safe props injection, error boundary handling)
│       └── ssg.py           # Static & dynamic route pre-renderer (.shetab/static/)
```

---

## 3. Phased Implementation Plan

### Phase 1 — Rendering Core, Per-Route Configuration & Native Python HTML *(Completed)*

**Goal:** Establish the foundational rendering subsystem, HTML error-page boundary, and Native Python HTML with zero new runtime dependencies.

- [x] **Metadata & Decorators (`src/shetabpy/core/metadata.py`, `src/shetabpy/routing/decorators.py`, `src/shetabpy/routing/registry.py`):**
  - Add `RenderMode = Literal["json", "python", "template", "react", "ssg"]` and `render: RenderMode | None = None` to `RouteMetadata` and `RouteDefinition`, plus `@GET`/`@POST`/`@PUT`/`@PATCH`/`@DELETE`/`@route`.
  - Validate `render` values and catch obvious compile-time return-annotation mismatches where annotated.
- [x] **Native Python HTML & Escaping (`src/shetabpy/rendering/html.py`):**
  - Implement `SafeHTML` (distinct trusted markup type — never implicitly wraps arbitrary `str`), `escape_html(value)` using stdlib `html.escape`, and safe interpolation helpers.
  - Implement `HTML(content, *, status_code=200, headers=None)` over `HTMLResponse` with cookie/header helpers and zero runtime HTML parsing.
  - Implement `StreamingHTMLResponse` built on `StreamingResponse` (`media_type="text/html; charset=utf-8"`).
  - Implement auto-escaped HTML error page rendering (`render_html_error_page(...)`) used when a rendered route raises `HTTPException` or an unhandled `500` error.
- [x] **Error Boundary & Instance Registry (`src/shetabpy/application.py`, `src/shetabpy/rendering/`):**
  - Define `RenderEngine` protocol and instance-scoped `RenderRegistry` on `Shetab`.
  - Track the matched route's `RenderMode` in the request/error boundary so `"python"`, `"template"`, `"react"`, and `"ssg"` routes emit HTML error pages (respecting `ShetabConfig.expose_error_details`, `CORSConfig`, `SecurityHeadersConfig`, and custom `@app.exception_handler(...)` hooks), while `"json"` / default routes continue emitting JSON `serialize_error(...)` envelopes.
- [x] **AOT Compiler Integration (`src/shetabpy/core/compiler.py`, `src/shetabpy/cli/main.py`, `src/shetabpy/typescript/`):**
  - Resolve each route's rendering dispatch path at compile time in both `compile_registry` and generated `.shetab/compiled_app.py`.
  - Record `render_mode` in `.shetab/manifest.json` and display it in `shetabpy routes`.
  - Update `.shetab/openapi.json` and `.shetab/types.ts` generation to handle non-JSON `text/html` routes cleanly.
- [x] **Tests:** Unit + integration tests for `HTML`, `SafeHTML` XSS escaping, headers/status/cookies, `StreamingHTMLResponse`, per-route `render="python"`, HTML error pages (`404`/`422`/`500` + `expose_error_details` + security headers), AOT `.shetab/compiled_app.py` parity, and zero-overhead verification.

---

### Phase 2 — Static File Serving & Routing Prerequisites *(Completed)*

**Goal:** Add the HTTP and routing primitives required for Vite asset delivery and SSG static HTML serving.

- [x] **HTTP `HEAD` Support (`src/shetabpy/core/metadata.py`, `src/shetabpy/routing/`):**
  - Extend `VALID_HTTP_METHODS` and matcher dispatch for `HEAD` requests on static and `GET` routes where appropriate.
- [x] **Static File Responder (`src/shetabpy/rendering/static.py`):**
  - Raw ASGI 3.0 static file responder with canonical path-traversal protection (`Path.resolve().is_relative_to(...)`), MIME type resolution, `ETag` / `If-None-Match` (`304 Not Modified`), `Cache-Control` (immutable hashed assets vs HTML), and chunked async reads.
- [x] **Static Mount / Prefix Dispatch (`src/shetabpy/application.py`, `src/shetabpy/core/compiler.py`):**
  - Mount static directories (e.g., `/_shetab/assets` and `.shetab/static`) onto `Shetab` and `.shetab/compiled_app.py` with fast prefix dispatch before fallback `404`.
- [x] **Tests:** Path traversal (`../`, URL-encoded `%2e%2e`, symlinks), `ETag`/`304`, `HEAD`, MIME types, and coexistence with dynamic API routes.

---

### Phase 3 — Jinja2 Template Engine & AOT Precompilation *(Completed)*

**Goal:** First-class Jinja2 template rendering with build-time discovery, validation, and precompilation while keeping Jinja2 strictly optional.

- [x] **Packaging & Config (`pyproject.toml`, `src/shetabpy/config.py`, `src/shetabpy/core/discovery.py`):**
  - Add `templates = ["jinja2>=3.1,<4", "markupsafe>=3.0,<4"]` optional extra in `pyproject.toml`.
  - Add `TemplateConfig` (template directories, autoescape default `True`, strict undefined option, dev reload flag) configured on `Shetab` and `[tool.shetabpy.templates]` in `pyproject.toml`.
  - Raise a clear `ConfigurationError` when `render="template"` or `Template(...)` is used without `shetabpy[templates]` installed.
- [x] **Template Primitive & Engine (`src/shetabpy/rendering/templates/`):**
  - `Template(name, context=None, *, status_code=200, headers=None)` response descriptor.
  - `JinjaTemplateEngine`: auto-escaping enabled by default, template inheritance (`extends`), `include`, macros, loops/conditionals, and clear missing-template / syntax error reporting.
  - **Development mode:** `FileSystemLoader` with `auto_reload=True` + extend `src/shetabpy/cli/watcher.py` to watch template directories.
  - **Production / AOT mode (`shetabpy build`):**
    1. Discover all templates under configured directories.
    2. Statically validate literal `Template("...")` references in route handlers at build time.
    3. Precompile templates via Jinja2 `Environment.compile_templates(...)` into `.shetab/templates/` (loaded via `ModuleLoader` at runtime — zero template parsing during HTTP requests).
    4. Record template inventory in `.shetab/manifest.json` and wire `ModuleLoader` into `.shetab/compiled_app.py`.
- [x] **Tests:** Interpolation, conditionals, loops, inheritance, includes/macros, auto-escaping XSS protection, missing-template error handling (including HTML error page output), dev reload vs AOT `ModuleLoader`, and verification that Python-only apps never import `jinja2`.

---

### Phase 4 — React SSR, Hydration & Isolated Vite / Node Runtime *(Completed)*

**Goal:** Production-grade React + TypeScript SSR with Vite bundling and client hydration, isolated behind an optional runtime adapter so Python-only apps never require Node.js or Vite.

- [x] **React Primitive & Config (`src/shetabpy/rendering/react/`):**
  - `React(component, props=None, *, title=None, meta=None, status_code=200, headers=None)` descriptor.
  - `ReactConfig` (`frontend_dir="frontend"`, `pages_dir="frontend/pages"`, `ssr_workers=1`, `ssr_timeout_seconds=5.0`, Vite config/mode options) wired into `Shetab` and `[tool.shetabpy.react]`.
- [x] **Component Discovery & Vite Asset Bundling (`bundler.py`, `manifest.py`):**
  - Discover page entries under `frontend/pages/*.tsx` and validate `React("Dashboard", ...)` component targets during `shetabpy check` / `shetabpy build`.
  - Define `FrontendBundler` protocol and `ViteBundler` adapter invoking `vite build` (emitting hashed client JS/CSS + `.vite/manifest.json` into `.shetab/assets/`) and `vite build --ssr` (emitting the SSR bundle into `.shetab/ssr/`), storing project-relative POSIX paths only.
  - Emit typed props contracts into `.shetab/types.ts` for Pydantic-typed React props.
- [x] **Persistent Node.js SSR Runtime (`runtime.py`):**
  - Spawn a long-lived Node.js worker pool on `Shetab` startup via `LifecycleManager.on_startup` and terminate cleanly on `LifecycleManager.on_shutdown` (integrating with `ShutdownController`).
  - Communicate over stdio newline-delimited JSON-RPC (request ID, component name, serialized props) with per-request timeout, automatic worker crash recovery/restart, and zero process-spawn-per-request overhead.
  - Support multi-worker Uvicorn (`--workers N`, where each Python worker manages its own Node worker) and lazy startup / clean teardown for `EphemeralAdapter`.
- [x] **Hydration & Security (`renderer.py`):**
  - Render full HTML shell referencing hashed Vite CSS/JS assets from the manifest.
  - Inject props via `<script type="application/json" id="__shetab_props__">` with strict `<`/`>`/`&`/`\u2028`/`\u2029` escaping (CSP-compatible, no inline executable script).
  - Provide minimal client hydration entry (`hydrateRoot`) + React Error Boundary support + clean Python-side HTML error page fallback when SSR fails or times out.
- [x] **CLI & Dev Workflow (`src/shetabpy/cli/watcher.py`, `src/shetabpy/cli/main.py`):**
  - Integrate Vite dev/rebuild handling into `shetabpy dev` on `.tsx`/`.ts`/`.css` edits and reload the SSR worker cleanly.
- [x] **Tests:** Real Node + Vite SSR HTML output, client hydration verification, XSS props escaping, Vite manifest asset lookup, worker reuse across requests, worker crash/timeout recovery, and proof that non-React apps run with Node/Vite absent.

---

### Phase 5 — Static Site Generation (SSG) & Unified AOT Pipeline *(Completed)*

**Goal:** Build-time static HTML generation for static and dynamic routes served directly as static assets without invoking Python controllers at request time.

- [x] **SSG Declaration API (`src/shetabpy/routing/`, `src/shetabpy/core/metadata.py`):**
  - Support `@GET("/pricing", render="ssg")` for static routes (Python HTML, Template, or React output).
  - Support dynamic routes via a typed `static_paths` provider (e.g., `@GET("/blog/{slug}", render="ssg", static_paths=get_blog_slugs)` supporting sync/async callables with optional DI injection).
- [x] **Build-Time Generation (`src/shetabpy/rendering/react/ssg.py`, `src/shetabpy/core/compiler.py`, `src/shetabpy/cli/main.py`):**
  - Extend `shetabpy build` (and `--ssg` / `--no-ssg` options):
    1. Run `Shetab` startup lifecycle (for DI/DB-backed `static_paths` and page loaders), render each static/dynamic route to `.shetab/static/<route>/index.html`, and run shutdown lifecycle cleanly.
    2. Record generated static routes in `.shetab/manifest.json` with a future-compatible metadata slot (e.g., `revalidate` / content hash) for later ISR support.
    3. Wire `.shetab/compiled_app.py` to dispatch SSG routes directly to the static file responder in O(1) — zero controller invocation at runtime, while preserving app-level middleware (CORS, security headers, logging).
- [x] **Tests:** Static SSG route generation, dynamic `/blog/{slug}` generation (including DI/DB data source), verification via mock/counter that Python controllers are **not** invoked during static HTTP requests, and `shetabpy build` + `shetabpy start` end-to-end verification.

---

### Phase 6 — Unified Example, Benchmarks & Documentation *(Completed)*

**Goal:** Prove all modes coexist seamlessly in one application, measure real performance characteristics, and publish complete documentation.

- [x] **Combined Example Application (`examples/multi_mode_app/`):**
  - Single `Shetab` application demonstrating:
    - `/` — Native Python HTML (`render="python"`)
    - `/about` — Jinja2 Template (`render="template"`)
    - `/blog/{slug}` — SSG (`render="ssg"`)
    - `/dashboard` — React SSR + Hydration (`render="react"`)
    - `/api/items` — JSON API
  - All sharing the same `@Service` DI, `AuthBackend`, middleware, `SecurityHeadersConfig`, and async SQLite database.
- [x] **Reproducible Benchmarks (`benchmarks/bench_rendering.py`):**
  - Mirror `benchmarks/bench_asgi.py` methodology comparing:
    1. Native Python HTML (`render="python"`)
    2. Precompiled Jinja2 Template (`render="template"`)
    3. React SSR via persistent Node worker (`render="react"`)
    4. Static SSG HTML delivery (`render="ssg"`)
    5. JSON baseline
  - Report throughput (req/s), P50/P95/P99 latency, and memory overhead (`tracemalloc`).
- [x] **Documentation:**
  - Create `docs/rendering.md` covering rendering architecture, Native Python HTML, Jinja2 Templates, React SSR (with Vite), React SSG, per-route config, combining modes, AOT pipeline, dev/prod workflows, benchmarks, and security.
  - Update `README.md` feature list and roadmap only after every phase passes verification.

---

## 4. Verification Gate (Required at the End of Every Phase)

Every phase must pass before moving to the next:

```bash
uv run ruff format --check src tests examples benchmarks
uv run ruff check src tests examples benchmarks
uv run pyright
uv run pytest -v
```

Specifically checking:
- `tests/architecture/test_architecture.py` passes (no global mutable state, no circular intra-package imports, no per-request discovery or recompilation, precomputed middleware pipeline).
- Core Python-only test suite passes with `jinja2` and `node`/`vite` unavailable or disabled.
- All generated `.shetab/` artifacts remain project-relative POSIX paths (Windows + POSIX portable).
