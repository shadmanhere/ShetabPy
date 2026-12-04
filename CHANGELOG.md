# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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
