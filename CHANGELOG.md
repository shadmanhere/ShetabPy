# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.3.0] - 2026-12-07

### Added
- **Declarative Routing & OpenAPI Annotations:** `@Version` / `version=`, `Query(alias=...)`, `include_in_schema=`, and `responses=` metadata propagated through AOT compilation and OpenAPI 3.1 schema generation.
- **Route/Controller Security & Middleware:** `@Authorize`, `@Public`, `@UseMiddleware`, `middlewares=` / `auth=` options, and `require_auth_by_default` (`SHETAB_REQUIRE_AUTH_BY_DEFAULT`) with automatic OpenAPI 3.1 `components.securitySchemes`, per-operation security scopes, and `401`/`403` responses.
- **Env-Switchable Caching & HTTP Response Headers:** `@Cache` with `SingleFlight` stampede coalescing and fail-open resilience, `CacheConfig` (`SHETAB_CACHE_*`) supporting `filesystem`, `memory`, `redis` (optional `[redis]` extra), `noop`, and custom factories, plus compile-time validated `@CacheControl` and stackable `@ResponseHeader`.
- **Rate Limiting, Trusted Proxies & CSRF Protection:** `@RateLimit` with `RateLimitConfig` (`SHETAB_RATE_LIMIT_*`) and `429` headers, right-to-left `Request.client_ip` resolution with `ShetabConfig.trusted_proxies` (`SHETAB_TRUSTED_PROXIES`), and `CSRFConfig`, `csrf_cookie_middleware`, `@Csrf`, and `@CsrfExempt`.
- **Streaming `multipart/form-data` Uploads & Storage:** `parse_multipart_stream`, `UploadedFile`, `MultipartFormData`, `File(...)`, and scalar `Form(alias=...)` binding, plus `StorageConfig` (`SHETAB_STORAGE_*`), `FilesystemStorageBackend`, `InMemoryStorageBackend`, lazy `S3StorageBackend` (optional `[s3]` extra for AWS S3, Cloudflare R2, and MinIO), and OpenAPI `multipart/form-data` + TypeScript `FormData` generation.
- **Database Transactions & Lifecycle Hooks:** Optional `[db]` `@Transactional` decorator for async route handlers, controller methods, and `@Service` methods with compile-time `Inject[AsyncSession]` validation, plus `@OnBoot(order=...)` and `@OnShutdown(order=...)` with full AOT `.shetab/compiled_app.py` and `manifest.json` parity.
- **Docs, Examples & Skills:** `examples/annotations_app.py`, `docs/annotations.md`, and updated v0.3 AI agent skills (`shetabpy skills update`).

### Changed
- **MIT License:** Relicensed ShetabPy from source-available (all rights reserved) to the MIT License ([LICENSE](LICENSE), PEP 639 `license = "MIT"` and `license-files = ["LICENSE"]` in `pyproject.toml`, and README MIT badge).

### Fixed
- **Hardened Error Handling:** Tracked `response_started` on ASGI `send`, added `X-Request-ID` correlation, rejected CR/LF and NUL bytes in headers/exceptions, sanitized image optimizer `502` responses, raised `ClientDisconnect` on mid-body disconnects, preserved field-level `FieldError` details (`400` on malformed JSON/UTF-8), suppressed `HEAD` error bodies, placed `security_headers` outermost over `cors_middleware`, added `Accept`-based JSON/HTML error negotiation and `WWW-Authenticate` on `401`, supported `(request, exc)` and status-code exception handlers, unwrapped `ExceptionGroup`s, added `CancelledError` startup rollback, and hardened `DevBuildWatcher`/CLI exit handling.

## [0.2.1] - 2026-12-05

### Added
- Standalone cross-platform `shetabpy` CLI binaries (`shetabpy-windows-x86_64.exe`, `shetabpy-0.2.1-setup.exe`, `shetabpy-linux-x86_64`, `shetabpy-macos-arm64`) built with PyInstaller via `scripts/cli_entrypoint.py` (automatically delegating project-scoped commands to local `.venv` when present).
- One-line cross-platform installers (`scripts/install.ps1` and `scripts/install.sh`) with `SHA256SUMS.txt` checksum verification and `PATH` setup.
- Automated `.github/workflows/release.yml` CI/CD pipeline running `ruff`, `pyright`, `pytest` (including Node/Vite integration tests), cross-platform binary builds, `uv build`, and GitHub Release publishing on `v*` tags.

## [0.2.0] - 2026-12-05

**v0.2.0 Multi-Mode Rendering & CLI Scaffolding** release of ShetabPy.

### Added

#### Multi-Mode Rendering Core & Native Python HTML
- Per-route `render="json" | "python" | "template" | "react" | "ssg"` configuration on `@GET`, `@POST`, `@PUT`, `@PATCH`, `@DELETE`, `@route`, `RouteDefinition`, and `Router`, backed by instance-scoped `RenderRegistry` and `RenderingConfig`.
- Native Python HTML primitives (`HTML`, `SafeHTML`, `safe_html`, `escape_html`, `html_format`, `StreamingHTMLResponse`) with zero template or Node.js overhead.
- Automatic content-aware HTML error pages (`404`/`422`/`500`) for HTML-rendered routes respecting `expose_error_details`, `CORSConfig`, `SecurityHeadersConfig`, and custom `@app.exception_handler` overrides.
- `text/html` OpenAPI 3.1 route schemas and TypeScript page props contract generation in `.shetab/openapi.json` and `.shetab/types.ts`.

#### Static File Serving & `HEAD` Support
- Raw ASGI 3.0 `StaticFileResponder` with canonical path-traversal and symlink protection, `ETag` / `If-None-Match` (`304 Not Modified`), `Cache-Control`, MIME detection, and chunked async reads.
- `StaticMount` prefix dispatch on `Shetab` and `.shetab/compiled_app.py`, plus HTTP `HEAD` dispatch support.

#### Jinja2 Templates & AOT Precompilation (`[templates]` extra)
- `Template`, `TemplateConfig`, and `JinjaTemplateEngine` with auto-escaping enabled by default, template inheritance, includes, macros, dev `auto_reload`, and template directory watching in `shetabpy dev`.
- Build-time template discovery, validation, and AOT precompilation into `.shetab/templates/` (`jinja2.ModuleLoader`).

#### React SSR, Vite Bundling & File-Based Routing
- `React`, `ReactConfig`, and `ViteBundler` (`FrontendBundler`) emitting hashed client hydration bundles, `.vite/manifest.json`, and SSR bundles into `.shetab/assets/` and `.shetab/ssr/`.
- Persistent stdio JSON-RPC `NodeSSRPool` managed by `LifecycleManager` with per-request timeouts, crash recovery/restarts, safe `<script type="application/json" id="__shetab_props__">` hydration, and React Error Boundaries.
- React Router DOM and Next.js Pages file-based routing (`index`, `[slug]`, `[...slug]`, `[[...slug]]`, `_layout.tsx`, `404.tsx`, `discover_file_routes`, `FileRoute`, `FileRoutingManifest`).

#### Next.js-Style Image Optimization (`[images]` extra)
- `ImageConfig`, `ImageManifest`, `ImageMetadata`, and `ImageOptimizerResponder` serving `/_shetab/image` with Pillow `Accept` AVIF/WebP negotiation, disk caching, single-flight coalescing, `RemoteImagePattern` SSRF guards, and SVG CSP sandbox headers.
- React `<Image />` component (`shetabpy/image`) and Python/Jinja2 `image_tag`, `build_image_url`, and `build_image_srcset` helpers.

#### Static Site Generation (SSG)
- `render="ssg"` routes with `DynamicSSGEngine` and DI-injected `static_paths` providers, rendered at build time (`shetabpy build [--no-ssg]`) into `.shetab/static/` and dispatched via O(1) static lookup in `.shetab/compiled_app.py`.

#### CLI Scaffolding & Versioned AI Skills
- Documented `.env.example` in the repository root and `shetabpy new` project scaffolds.
- `shetabpy generate` (`g module|controller|service|repository|model`) scaffolding and sample `items` module in `shetabpy new`.
- Versioned `.agents/skills/` scaffolding in `shetabpy new` and `shetabpy skills status|update` CLI management.

#### Examples, Benchmarks & Documentation
- Unified `examples/multi_mode_app/` demonstrating Python HTML, Jinja2, SSG, React SSR + Router + `<Image />`, `/_shetab/image`, and JSON API routes sharing DI, auth, and async SQLite.
- Reproducible `benchmarks/bench_rendering.py` suite plus `docs/rendering.md` and `docs/rendering-roadmap.md`.

## [0.1.0] - 2026-12-04

Initial **v0.1.0 Backend & Runtime Foundation** release of ShetabPy — an AOT-first, async-first, strictly typed Python web framework built directly on raw ASGI 3.0.

### Added

#### Core ASGI 3.0 Runtime & Configuration (Phase 1)
- `Shetab` ASGI 3.0 application entrypoint with per-instance isolated `AppState`, precomputed middleware pipelines, custom typed exception handlers, and zero global mutable state.
- Immutable `ShetabConfig` (`SHETAB_*` environment variables and `.env` support) via `pydantic-settings`.
- Explicit FIFO startup / LIFO shutdown `LifecycleManager` with rollback on startup failure and ASGI Lifespan 2.0 support.
- Async-safe `RequestContext` propagated via `ContextVar`.
- Structured text and JSON logging with recursive secret redaction (`password`, `token`, `secret`, `api_key`, etc.).
- Structured error hierarchy (`ShetabError`, `HTTPException`, `RouteValidationError`, `DIError`, `CompilationError`, `ConfigurationError`) and Pydantic-serialized error responses.

#### AOT Routing & Compiler (Phase 2)
- Metadata-only decorators: `@GET`, `@POST`, `@PUT`, `@PATCH`, `@DELETE`, `@route`, `@Controller`, and composable `Router`.
- Two-tier route matcher combining `O(1)` exact static path lookup with a compact segment radix trie and automatic `405 Allow` responses.
- Build-time route signature validation, structural duplicate detection, and Pydantic JSON body validation.
- AST-filtered module discovery (`[tool.shetabpy]` config support) and AOT codegen emitting standalone `.shetab/compiled_app.py` and `.shetab/manifest.json` using strictly relative paths.
- `shetabpy` CLI with `new`, `check`, `routes`, `build`, `dev`, `start`, and `generate types`.

#### Compile-Time Dependency Injection (Phase 3)
- PEP 695 `Inject[T]` typing marker with `@Service`, `@Provider`, and `Scope` (`APPLICATION`, `REQUEST`, `TRANSIENT`).
- Build-time graph validation catching missing providers, duplicate providers, circular dependencies, and direct/transitive captive dependencies (`APPLICATION -> REQUEST`).
- Runtime `DIContainer` and `RequestScope` with deterministic `AsyncExitStack` teardown (`throw`/`athrow` support for generator providers) and per-app test overrides (`app.override()`).
- True AOT DI graph inlining in `.shetab/compiled_app.py` for non-generator dependencies (preserving `RequestScope` fallback when overrides or generator teardown apply).

#### HTTP Abstractions, Middleware & Security (Phase 4)
- Immutable `Headers`, `MutableHeaders` (preserving multi-value headers and `Set-Cookie`, rejecting CR/LF injection), and `parse_cookies`.
- Lean `Request` wrapper and `Response`, `JSONResponse`, `PlainTextResponse`, `HTMLResponse`, `RedirectResponse`, and `StreamingResponse` (async and sync generators).
- Typed `Header`, `Cookie`, and `Form` parameter bindings integrated into AOT compilation.
- Security defaults: `CORSConfig` / `cors_middleware`, `SecurityHeadersConfig` / `security_headers_middleware`, streaming `body_size_limit_middleware`, and `AuthBackend` / `auth_middleware` / `require_auth` hooks.
- Automatic preservation of app-level `CORSConfig`, `SecurityHeadersConfig`, and custom middlewares during `shetabpy build`.

#### Async Database & Migrations (Phase 5, `[db]` extra)
- Immutable `DatabaseConfig` (`SHETAB_DB_*` env / `.env` loading), `DatabaseAdapter` protocol, `SQLAlchemyDatabase`, and `create_sqlalchemy_providers`.
- Async SQLite (`sqlite+aiosqlite`) and pool/NullPool lifecycle management with `transaction()` savepoint helper and detached ORM-to-DTO `map_model` / `map_models` helpers.
- Programmatic Alembic helpers (`build_alembic_config`, `render_alembic_env_template`, `upgrade_head`, `downgrade`).

#### TypeScript & Static OpenAPI 3.1 Generation (Phase 6)
- Static TypeScript interfaces, enums, literal/union types, and typed `ApiRoutes` map emitted to `.shetab/types.ts`.
- Static OpenAPI 3.1 JSON generation emitted to `.shetab/openapi.json` without runtime overhead.

#### Production Readiness, CLI Watcher & Benchmarks (Phase 7 + Polish)
- Dual execution adapters sharing the same compiled app: `PersistentWorkerAdapter` (single/multi-worker Uvicorn) and `EphemeralAdapter` (cold-start / serverless event invocations).
- `HealthRegistry` (`/healthz`, `/readyz` probes) and `ShutdownController` for graceful request draining.
- `DevBuildWatcher` source watcher in `shetabpy dev` for automatic `.shetab/` rebuilds and Uvicorn reload on source edits.
- Local `[tool.uv.sources]` auto-configuration in `shetabpy new` (`--shetabpy-path` and checkout detection).
- Reproducible in-process ASGI benchmark suite (`benchmarks/bench_asgi.py`) comparing minimal raw ASGI, Starlette, FastAPI, ShetabPy in-memory, and ShetabPy AOT.
- Runnable examples (`examples/`) and multi-stage container setup (`examples/docker/Dockerfile`).
