# Multi-Mode Rendering Architecture

ShetabPy provides a unified, Ahead-of-Time (AOT) compiled rendering subsystem that supports **JSON APIs**, **Native Python HTML**, **Jinja2 Templates**, **React SSR with Hydration**, and **Static Site Generation (SSG)** within a single `Shetab` application.

Every route chooses its own rendering strategy independently via `render=...` while sharing the exact same DI container, authentication, middleware pipeline, security headers, logging, database sessions, and exception handling.

---

## 1. Architecture Overview

```text
HTTP Request
   │
   ▼
Middleware Chain (CORS, SecurityHeaders, BodyLimit, Auth, Shutdown)
   │
   ▼
RouteMatcher (O(1) static dict + radix tree + HEAD support)
   │
   ├─► render="json" (default) ──► JSON bytes (`pydantic_core.to_json`)
   ├─► render="python"         ──► Native Python HTML (`HTML`, `SafeHTML`, `StreamingHTMLResponse`)
   ├─► render="template"       ──► `JinjaTemplateEngine` (dev `FileSystemLoader` / prod `ModuleLoader`)
   ├─► render="react"          ──► `ReactRenderer` ─► `NodeSSRPool` + Vite assets
   └─► render="ssg"            ──► Build-time pre-generated `.html` ─► O(1) `serve_static_file`
```

Key architectural principles:

- **Instance-scoped state:** Rendering configuration (`RenderingConfig`, `TemplateConfig`, `ReactConfig`) and engine registrations live on each `Shetab` application instance via `RenderRegistry`.
- **Zero cross-mode overhead:** Routes using JSON, Native Python HTML, Jinja2 templates, or SSG never start or invoke Node.js.
- **AOT mode specialization:** At build time (`shetabpy build`), `compile_registry` / codegen inspects each route's resolved `render_mode` and emits direct dispatch calls without per-request mode branching or reflection.

---

## 2. Per-Route Rendering Configuration

Routes accept `render` on `@GET`, `@HEAD`, `@POST`, `@PUT`, `@PATCH`, `@DELETE`, and `@route`, as well as route groups (`Router(..., prefix=...)`):

```python
from shetabpy import GET, HTML, React, Template

@GET("/", render="python")
async def home() -> HTML:
    return HTML("<h1>Home</h1>")

@GET("/about", render="template")
async def about() -> Template:
    return Template("pages/about.html", {"title": "About"})

@GET("/dashboard", render="react")
async def dashboard() -> React:
    return React("Dashboard", props={"title": "Dashboard"})

@GET("/blog/{slug}", render="ssg", static_paths=["intro", "aot"])
async def blog(slug: str) -> HTML:
    return HTML(f"<article><h1>{slug}</h1></article>")

@GET("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
```

Supported modes (`VALID_RENDER_MODES`):

- `"json"` (default when omitted and `RenderingConfig.default_mode` is unset)
- `"python"`
- `"template"`
- `"react"`
- `"ssg"`

### Application-Wide Default Mode

Set a fallback mode for routes that omit `render=...` with `RenderingConfig`:

```python
from shetabpy import RenderingConfig, Shetab

app = Shetab(rendering=RenderingConfig(default_mode="python"))
```

### Content-Aware HTML Error Pages

Routes configured with an HTML-oriented mode (`render in {"python", "template", "react", "ssg"}`, or inherited via `RenderingConfig(default_mode=...)`) automatically return escaped `text/html; charset=utf-8` error pages when raising `HTTPException` or unhandled `500` errors.

- JSON routes keep structured JSON error envelopes (`ErrorResponse`).
- Custom `@app.exception_handler(...)` handlers take precedence over default HTML/JSON formatting.
- Exception details in `500` HTML error pages follow `ShetabConfig.expose_error_details`.
- Middleware headers (`CORSConfig`, `SecurityHeadersConfig`) remain preserved on both HTML and JSON error responses.

---

## 3. Native Python HTML (`render="python"`)

Return `HTML`, `SafeHTML`, `HTMLResponse`, or `StreamingHTMLResponse` directly from Python route handlers with zero template parsing or JS runtime dependencies.

### Primitives & Escaping

```python
from shetabpy import GET, HTML, SafeHTML, html_format, safe_html

@GET("/welcome", render="python")
async def welcome(name: str = "Developer") -> SafeHTML:
    nav = safe_html('<nav><a href="/">Home</a></nav>')
    return html_format(
        "<!DOCTYPE html><html><body>{nav}<h1>Hello {name}</h1></body></html>",
        nav=nav,
        name=name,
    )
```

- **`SafeHTML` / `safe_html(str)`**: Immutable wrapper distinguishing developer-trusted HTML markup from plain strings. Concatenating a plain `str` onto `SafeHTML` (`safe + raw_str` or `raw_str + safe`) and `SafeHTML.join(...)` automatically HTML-escape plain strings.
- **`escape_html(value)`**: Converts arbitrary objects to `SafeHTML` via `html.escape(..., quote=True)` unless the object already implements `__html__()`.
- **`html_format(template, *args, **kwargs)`**: `str.format`-style interpolation that inserts `SafeHTML` verbatim while HTML-escaping plain string arguments.
- **`safe_json_for_script(value)`**: Serializes Python/Pydantic data via `pydantic_core.to_json` with `<`, `>`, `&`, `\u2028`, and `\u2029` escaped for safe inline `<script>` embedding.
- **`HTML(content, status_code=200, headers=None)`**: `HTMLResponse` subclass supporting cookies (`set_cookie`, `delete_cookie`), custom headers, and explicit status codes.
- **`StreamingHTMLResponse(content, status_code=200, headers=None)`**: Zero-buffering chunked ASGI streaming supporting `bytes`, `str`, and `SafeHTML` chunks.

---

## 4. Python Templates with Jinja2 (`render="template"`)

Template rendering is an optional extra built on Jinja2 and `MarkupSafe`:

```bash
uv add "shetabpy[templates]"
```

### Configuration

Configure via Python or `pyproject.toml`:

```python
from shetabpy import Shetab, TemplateConfig

app = Shetab(
    templates=TemplateConfig(
        directories=("templates",),
        autoescape=True,
        strict_undefined=False,
    )
)
```

```toml
[tool.shetabpy.templates]
directories = ["templates"]
autoescape = true
strict_undefined = false
```

Recommended layout:

```text
templates/
├── layouts/
│   └── base.html
├── components/
│   └── navbar.html
└── pages/
    └── about.html
```

### Route Handler & Descriptor

```python
from shetabpy import GET, Template

@GET("/about", render="template")
async def about() -> Template:
    return Template(
        "pages/about.html",
        {"title": "About", "items": ["Fast", "AOT", "Typed"]},
    )
```

`Template` supports `status_code`, `headers`, `set_cookie(...)`, and `delete_cookie(...)`.

### Development vs. AOT Production Precompilation

- **Development (`Shetab(...)` in-memory / `shetabpy dev`):** Uses Jinja2's `FileSystemLoader` with `auto_reload` enabled by default (`config.is_dev` / `debug=True`), plus template file watching in `shetabpy dev`.
- **AOT Production (`shetabpy build`):**
  1. Discovers templates across configured `directories`.
  2. Validates static string `Template("...", ...)` references at check/build time (raising `RenderError` on missing templates).
  3. Compiles templates to Python bytecode modules under `.shetab/templates/` (`compile_templates`).
  4. Emits `.shetab/compiled_app.py` configured with `JinjaTemplateEngine` backed by `jinja2.ModuleLoader`, avoiding template parsing and filesystem reloads during production requests.

---

## 5. React SSR & Vite Hydration (`render="react"`)

React and TypeScript pages are compiled with **Vite** (`vite build` + `vite build --ssr`) and rendered server-side by an isolated, reusable persistent Node worker pool (`NodeSSRPool`).

### Project Setup

Install Vite, React, and (for routing) React Router DOM in your frontend workspace (Node.js 20+ recommended):

```bash
npm install react react-dom react-router-dom
npm install -D vite @vitejs/plugin-react typescript @types/react @types/react-dom
```

Configure `ReactConfig` in Python or `pyproject.toml`:

```python
from shetabpy import ReactConfig, Shetab

app = Shetab(
    react=ReactConfig(
        frontend_dir="frontend",
        pages_dir="frontend/pages",
        assets_url_prefix="/_shetab/assets",
        ssr_workers=2,
        ssr_timeout_seconds=5.0,
        title="My ShetabPy App",
        file_routing=True,
        router=True,
        route_prefix="",
    )
)
```

```toml
[tool.shetabpy.react]
frontend_dir = "frontend"
pages_dir = "frontend/pages"
assets_url_prefix = "/_shetab/assets"
ssr_workers = 2
ssr_timeout_seconds = 5.0
file_routing = true
router = true
route_prefix = ""
```

Expected page convention: each page component exported as `export default` inside `pages_dir` (`.tsx`, `.ts`, `.jsx`, `.js`) is discovered automatically:

```text
frontend/
├── styles.css
├── components/
│   └── Navbar.tsx
└── pages/
    └── Dashboard.tsx
```

### Controller / Route Usage

```python
from shetabpy import GET, React

@GET("/dashboard", render="react")
async def dashboard() -> React:
    return React(
        "Dashboard",
        props={"user": "Admin", "items": [{"id": 1, "name": "AOT Compiler"}]},
        title="Dashboard — My App",
        meta={"description": "Live dashboard"},
    )
```

- **Props Serialization:** `React.props` accepts any mapping or Pydantic `BaseModel` (serialized via `pydantic_core` before embedding via `safe_json_for_script` into `<script id="__shetab_props__" type="application/json">`).
- **Vite Dual Build (`ViteBundler`):**
  - Client build emits hashed JS/CSS bundles and Vite manifest into `.shetab/assets/` (served automatically via `StaticMount` under `assets_url_prefix`).
  - SSR build emits the server bundle and entry point into `.shetab/ssr/ssr-entry.mjs`.
- **Hydration & Error Boundaries:** `ViteBundler` generates synthetic client/SSR entries wrapping pages in React Error Boundaries and hydrating with `hydrateRoot(root, ...)` on top of `createElement`.
- **Worker Pool Isolation (`NodeSSRPool`):** Long-lived Node worker subprocesses communicate over newline-delimited JSON stdin/stdout, bound to app `on_startup` / `on_shutdown` lifecycle hooks. Timed-out or crashed workers are automatically recycled, and non-React routes never touch the pool.

### React Router DOM & Next.js Pages File-Based Routing

When `react-router-dom` is installed and `ReactConfig.router=True` (default), `ViteBundler` wraps SSR (`StaticRouter`) and client hydration (`BrowserRouter`) automatically so `<Link>`, `useLocation()`, `useNavigate()`, and `useParams()` work across both Python-controller React routes and file-based routes.

Enable Next.js Pages Router directory scanning with `ReactConfig(file_routing=True)`:

| File Under `pages_dir` | ShetabPy Path | React Router Path | Behavior |
|---|---|---|---|
| `index.tsx` | `/` | `/` | Static index route |
| `about.tsx` | `/about` | `/about` | Static page route |
| `blog/index.tsx` | `/blog` | `/blog` | Nested folder index |
| `blog/[slug].tsx` | `/blog/{slug}` | `/blog/:slug` | Single dynamic parameter |
| `docs/[...slug].tsx` | `/docs/{*slug}` | `/docs/*` | Catch-all multi-segment parameter (`"a/b/c"`) |
| `guides/[[...slug]].tsx` | `/guides` & `/guides/{*slug}` | `/guides` & `/guides/*` | Optional catch-all (matches base & subpaths) |
| `_layout.tsx` | — | `<Route element={<Layout />}>` | Nested layout wrapping `<Outlet />` |
| `404.tsx` | — | `<Route path="*">` | Custom React 404 fallback page |
| `_error.tsx` | — | Error boundary fallback | Custom React Error Boundary UI |

Key behaviors:

- **Explicit Python precedence:** Any explicit `@GET("/blog/{slug}", render="react")` controller overrides the matching file route so you can inject server DI/DB props while still inheriting `_layout.tsx` and client routing; client transitions pass `{ params, query }` automatically, and `useShetabProps()` exposes resolved props to nested components.
- **Inspectable & AOT-compiled:** Run `discover_file_routes(pages_dir)` directly or inspect generated file routes with `shetabpy routes` and `.shetab/manifest.json` (`"file_routes"`).

---

## 6. Image Optimization (`/_shetab/image`)

ShetabPy provides Next.js-style image optimization powered by Pillow (`uv add "shetabpy[images]"`), serving responsive WebP/AVIF/JPEG/PNG variants from `/_shetab/image` with disk caching and first-class React, Python, and Jinja2 integration.

### Configuration

```python
from shetabpy import ImageConfig, RemoteImagePattern, Shetab

app = Shetab(
    images=ImageConfig(
        endpoint="/_shetab/image",
        source_dirs=("public",),
        cache_dir=".shetab/cache/images",
        formats=("image/avif", "image/webp"),
        default_quality=75,
        minimum_cache_ttl=60,
        remote_patterns=(
            RemoteImagePattern(protocol="https", hostname="*.cdn.example.com", pathname="/media/**"),
        ),
    )
)
```

```toml
[tool.shetabpy.images]
endpoint = "/_shetab/image"
source_dirs = ["public"]
cache_dir = ".shetab/cache/images"
formats = ["image/avif", "image/webp"]
default_quality = 75
```

### Runtime Optimization Endpoint

- **`GET` / `HEAD` `/_shetab/image?url=...&w=...&q=...`:**
  - Enforces allowed widths (`ImageConfig.device_sizes + image_sizes`), preventing arbitrary dimension abuse.
  - Negotiates `AVIF` or `WebP` from the client's `Accept` header (falling back cleanly to source PNG/JPEG).
  - Applies EXIF orientation normalization and LANCZOS downscaling without upscaling beyond natural image dimensions.
  - Caches encoded variants atomically on disk under `cache_dir` with SHA-256 keys, per-key `asyncio.Lock` single-flight deduplication, `ETag` / `304 Not Modified`, `Vary: Accept`, `Cache-Control`, and `X-Shetab-Image-Cache: HIT | MISS`.

### React `<Image />`, Jinja2 & Native Python Helpers

- **React (`import Image from "shetabpy/image"`):** Next.js-compatible `<Image src="/images/hero.png" alt="Hero" width={640} sizes="100vw" placeholder="blur" priority />` generating responsive `srcSet`, automatic width/height aspect ratio, and base64 LQIP blur placeholders from build-time `.shetab/image-manifest.json`.
- **Jinja2 Templates:** Call `{{ shetab_image('/images/hero.png', 'Hero', width=640, placeholder='blur') }}` or `{{ image_url('/images/hero.png', 640, 80) }}` in any template.
- **Native Python HTML:** Call `image_tag(...)`, `build_image_url(...)`, and `build_image_srcset(...)` returning escaped `SafeHTML`.

---

## 7. Static Site Generation (`render="ssg"`)

Routes marked `render="ssg"` generate static `.html` files during `shetabpy build --ssg` and dispatch in **O(1)** at runtime via `serve_static_file` without invoking Python route handlers.

### Static and Parameterized SSG Routes

```python
from shetabpy import GET, HTML, Inject, Service, Scope

@Service(scope=Scope.APPLICATION)
class BlogCatalog:
    def slugs(self) -> list[str]:
        return ["aot-rendering", "vite-ssr"]

async def get_blog_slugs(catalog: Inject[BlogCatalog]) -> list[str]:
    return catalog.slugs()

@GET("/pricing", render="ssg")
async def pricing() -> HTML:
    return HTML("<h1>Pricing</h1>")

@GET("/blog/{slug}", render="ssg", static_paths=get_blog_slugs)
async def blog_post(slug: str) -> HTML:
    return HTML(f"<article><h1>{slug}</h1></article>")
```

Rules validated by `RouteRegistry` at compile/startup time:

- `render="ssg"` is restricted to `GET` routes.
- Any parameterized SSG route (`{slug}`, etc.) must supply `static_paths` (an iterable of path strings / param dicts, or a sync/async callable optionally using `Inject[...]`).
- SSG handlers can produce HTML using Native Python HTML (`HTML`/`SafeHTML`), Jinja2 (`Template`), or React SSR (`React`).

### Build-Time Output & Runtime Behavior

- `shetabpy build --scan app --ssg` (enabled by default; disable with `--no-ssg`) runs each SSG route across all static paths, writes HTML files under `.shetab/ssg/`, records `SSGPageRecord` entries (`url_path`, `file_path`, `source_route`, `sha256`, `revalidate`) in `.shetab/manifest.json`, and compiles static `GET` handlers serving those files directly from disk.
- During `shetabpy dev` (in-memory runtime without `--ssg` build artifacts), `DynamicSSGEngine` executes the route handler dynamically so edits show up immediately.
- `SSGPageRecord.revalidate` is modeled in `manifest.json` as the forward-compatible hook for future Incremental Static Regeneration (ISR).

---

## 8. Combining Modes in One Application

See [`examples/multi_mode_app/`](../examples/multi_mode_app/README.md) for a complete runnable application where one `Shetab` instance serves:

- `/` — Native Python HTML (`render="python"`)
- `/about` — Precompiled Jinja2 Template (`render="template"`)
- `/blog/{slug}` — SSG with DI-backed `static_paths` (`render="ssg"`)
- `/dashboard` — React SSR + Hydration (`render="react"`)
- `/api/items` — JSON API (`render="json"`)

All routes share a single `@Service` / `@Provider` async SQLAlchemy SQLite database (`SQLAlchemyDatabase`), bearer `AuthBackend` middleware, and `SecurityHeadersConfig`.

---

## 9. AOT Build, Dev & Deployment Workflows

### CLI Commands

```bash
# Inspect routes and resolved render modes
uv run shetabpy routes --scan app

# Validate DI, routes, template references, React page entries, and SSG configuration
uv run shetabpy check --scan app

# Run full AOT compilation (Python handlers, compiled Jinja2, Vite client/SSR, SSG HTML)
uv run shetabpy build --scan app

# Skip SSG generation during a fast code build
uv run shetabpy build --scan app --no-ssg

# Live dev server watching Python files and template directories
uv run shetabpy dev --scan app --reload

# Start production Uvicorn workers from .shetab/compiled_app.py
uv run shetabpy start --workers 2
```

### Generated `.shetab/` Artifacts

- `.shetab/compiled_app.py` — Compiled ASGI handlers, DI graph, static mounts, `ModuleLoader` template engine, `NodeSSRPool` hooks, and O(1) SSG dispatchers.
- `.shetab/manifest.json` — Schema v2 route/DI manifest including `templates`, `react_pages`, and `ssg_pages`.
- `.shetab/templates/` — Precompiled Jinja2 Python bytecode modules.
- `.shetab/assets/` — Vite client JS/CSS bundles and asset manifest.
- `.shetab/ssr/` — Vite SSR Node bundle (`ssr-entry.mjs`).
- `.shetab/ssg/` — Pre-generated static HTML files for SSG routes.
- `.shetab/image-manifest.json` — Natural dimensions and base64 LQIP blur previews for static images discovered in `ImageConfig.source_dirs`.
- `.shetab/types.ts` & `.shetab/openapi.json` — TypeScript `ApiRoutes` (JSON API routes) and OpenAPI 3.1 schema (including `text/html` content types for rendered routes).

---

## 10. Benchmarks

Measured in-process on Windows 11 with Python 3.14.6 using [`benchmarks/bench_rendering.py`](../benchmarks/bench_rendering.py) (`--iterations 500`, `--warmup 50`, full AOT compiled artifact build time including SSG + Vite: `1955.5 ms`):

| Rendering Mode | Route | Throughput (req/s) | P50 (us) | P95 (us) | P99 (us) | Peak Traced Heap (KiB) |
|---|---|---:|---:|---:|---:|---:|
| JSON baseline | `/api/json` | 30,304.3 | 28.2 | 41.8 | 76.2 | 18.2 |
| Native Python HTML | `/python-html` | 24,289.1 | 38.2 | 45.3 | 62.1 | 20.3 |
| Precompiled Jinja2 | `/template` | 3,489.5 | 250.1 | 464.6 | 639.9 | 42.6 |
| Static SSG HTML | `/ssg` | 1,788.1 | 529.8 | 739.4 | 964.6 | 37.1 |
| React SSR (Node Pool) | `/react-ssr` | 1,720.3 | 545.5 | 889.1 | 1,043.0 | 251.8 |

Takeaways:

- **Native Python HTML** runs at **~24.3k req/s (38.2 us P50)** with minimal heap overhead (`20.3 KiB`), close to raw JSON dispatch.
- **Precompiled Jinja2 (`ModuleLoader`)** delivers **~3.5k req/s (250.1 us P50)** without runtime template parsing.
- **React SSR (`NodeSSRPool`)** sustains **~1.7k req/s (545.5 us P50)** in-process across persistent Node workers without spawning new Node processes per request.
- Reproduce anytime with:

```bash
uv run python benchmarks/bench_rendering.py --iterations 500
```

---

## 11. Security Considerations

1. **Explicit Trust Boundaries (`SafeHTML`):** Never pass untrusted user input directly to `HTML(...)` or `safe_html(...)`. Prefer `html_format(...)` or `escape_html(...)` so all plain string arguments are HTML-escaped.
2. **Jinja2 Autoescape:** `TemplateConfig.autoescape` defaults to `True` and should remain enabled for HTML rendering.
3. **Script Injection Protection:** Inline React hydration payloads and helper JSON blobs pass through `safe_json_for_script(...)`, neutralizing `</script>`, `&`, and Unicode line separators (`\u2028`, `\u2029`).
4. **Static Path Traversal Prevention:** `StaticFileResponder` / `serve_static_file` and `resolve_local_image` reject null bytes, URL-encoded traversal segments, backslashes, and resolved paths escaping configured root directories or matching external symlinks.
5. **Image SSRF & SVG Protections:** Remote image URLs must match `ImageConfig.remote_patterns`, resolved IPs are checked to block loopback/private/link-local/multicast ranges, `ImageConfig.max_pixels` & `max_source_bytes` bound memory, and SVGs return `400` unless `dangerously_allow_svg=True` (with strict CSP sandbox + `Content-Disposition: attachment` headers).
6. **Security Headers & Error Leakage:** Combine `SecurityHeadersConfig` with `ShetabConfig(expose_error_details=False)` in production so HTML error pages omit internal stack traces and traceback frames.
