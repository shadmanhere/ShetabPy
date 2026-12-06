# ShetabPy — Phase 0 Repository & Architecture Assessment

## 1. Repository Audit (Initial State)

Before Phase 1 implementation, the repository contained:

- `README.md`: Architectural vision describing AOT-first processing, decorator-driven routing, compile-time dependency injection, dual execution models (Persistent Worker vs. Ephemeral/Cold-Start), deployment independence, and future React/TypeScript integration.
- `LICENSE`: Initially a source-available copyright notice by Desi Script (subsequently switched to the MIT License).
- `.gitignore`: Previously ignored only `temp/`.
- **Source code & tooling:** None — greenfield repository with no `pyproject.toml`, Python package files, dependencies, or tests.

## 2. Foundation Architecture Decisions

1. **Tooling & Environment (`uv` + `hatchling`):** All package management, virtual environments, lockfiles (`uv.lock`), and tool execution run through `uv` targeting Python 3.12+.
2. **Raw ASGI 3.0 HTTP Core:** Rather than wrapping Starlette, ShetabPy implements a minimal, strictly typed ASGI 3.0 core (`shetabpy.core.asgi`) so later AOT routing and compiled handlers avoid Starlette's per-request allocation and dispatch overhead.
3. **Zero Global Mutable State:** `Shetab` instances own isolated configuration (`ShetabConfig`), `AppState`, `LifecycleManager`, loggers, and exception handlers. Per-request metadata uses `contextvars.ContextVar` (`RequestContext`).
4. **Strict Static Typing & Fast Error Serialization:** All public and internal modules pass Pyright in `strict` mode without `Any` placeholders. Error envelopes serialize directly to UTF-8 `bytes` via a pre-built Pydantic v2 `TypeAdapter`.
5. **Sensitive Log Redaction:** Structured JSON and text formatters redact secret/token/password/authorization fields automatically.

## 3. Phase 1 Implemented Scope

- `pyproject.toml` (`hatchling`, `pydantic`, `pydantic-settings`, `uvicorn`, `pytest`, `pytest-asyncio`, `httpx`, `ruff`, `pyright`).
- `shetabpy.config.ShetabConfig` (`SHETAB_*` environment loading, frozen config, production error-masking guard).
- `shetabpy.exceptions` (`ShetabError`, `ConfigurationError`, `LifecycleError`, `HTTPException`, `serialize_error`).
- `shetabpy.logging` (`JsonLogFormatter`, `TextLogFormatter`, `redact_mapping`, `configure_logging`).
- `shetabpy.core.asgi` (strict ASGI 3.0 types, `send_bytes`, `send_json_bytes`, `send_text`).
- `shetabpy.core.context` (`AppState`, `RequestContext`, `request_context_scope`).
- `shetabpy.core.lifecycle` (`LifecycleManager` with FIFO startup, rollback on startup failure, LIFO shutdown, and ASGI Lifespan 2.0 protocol).
- `shetabpy.application.Shetab` (ASGI entrypoint, exception MRO resolution, safe 500 masking).
- `examples/minimal_app.py` and unit/integration/architecture tests under `tests/`.

## 4. Phase 2 Implemented Scope

- `shetabpy.core.metadata`: Immutable `RouteMetadata`, `ControllerMetadata`, `ParamSpec`, and `RouteDefinition` structures (storing project-relative POSIX source paths only).
- `shetabpy.routing.decorators`: Metadata-only `@GET`, `@POST`, `@PUT`, `@PATCH`, `@DELETE`, `@route`, and `@Controller` decorators with zero global mutable state.
- `shetabpy.routing.router`: Instance-scoped `Router` supporting prefix/tag composition and nested `include_router(...)`.
- `shetabpy.routing.matching`: Path normalization, canonical structural conflict keys, and a two-tier `RouteMatcher` (O(1) static table + segment trie with 405 `Allow` support).
- `shetabpy.routing.registry`: Strict signature/annotation validation and frozen `RouteRegistry` with `DuplicateRouteError` detection.
- `shetabpy.core.discovery`: AST-filtered module discovery (skipping modules that do not reference ShetabPy before importing) and `[tool.shetabpy]` `pyproject.toml` config loading.
- `shetabpy.core.compiler`: Pre-compiled `TypeAdapter` JSON validation/serialization, thread-pool offloading for sync handlers, in-memory compilation (`compile_registry`), and AOT codegen emitting `.shetab/compiled_app.py` and `.shetab/manifest.json` without absolute paths.
- `shetabpy.cli.main`: `shetabpy build`, `shetabpy check`, and `shetabpy routes` commands.

## 5. Phase 3 Implemented Scope

- `shetabpy.di.scopes`: `Scope` (`TRANSIENT`, `REQUEST`, `APPLICATION`), PEP 695 `type Inject[T] = Annotated[T, _INJECT_MARKER]`, and `extract_inject_type` supporting both PEP 695 `TypeAliasType` and `Annotated` inspection.
- `shetabpy.di.providers`: Metadata-only `@Service` (class registration, default `APPLICATION`, `provides=` interface binding) and `@Provider` (sync/async factories and sync/async `yield` generators) with zero global state.
- `shetabpy.di.resolver`: `DependencyGraph` validating missing providers, circular dependency chains, direct/transitive captive dependencies (`APPLICATION -> ... -> REQUEST`), and topological startup ordering.
- `shetabpy.di.container`: Instance-scoped `DIContainer`, `RequestScope` (`AsyncExitStack` LIFO teardown with `throw`/`athrow` exception propagation), and persistent/context-managed `app.override(...)` test overrides.
- Integration with `shetabpy.routing.registry` (route + `@Controller` constructor `Inject[T]` support), `shetabpy.core.discovery`, `shetabpy.core.compiler` (in-memory + AOT `.shetab/compiled_app.py` and `manifest.json` DI wiring), `Shetab`, and `shetabpy check`/`build`.

## 6. Phase 4 Implemented Scope

- `shetabpy.http.headers`: Case-insensitive `Headers`, multi-value `MutableHeaders`, cookie parsing (`parse_cookies`), and `format_set_cookie` with secure defaults (`Secure`, `HttpOnly`, `SameSite=Lax`) and CR/LF injection prevention.
- `shetabpy.http.params`: Typed `Header`, `Cookie`, and `Form` `Annotated` markers integrated into `shetabpy.routing.registry` and `shetabpy.core.compiler` (including AOT `.shetab/compiled_app.py` codegen).
- `shetabpy.http.request` & `shetabpy.http.response`: Lean raw ASGI 3.0 `Request` (`body`, `text`, `json`, `form`, `cookies`, `headers`, `query_params`) and `Response` subclasses (`JSONResponse`, `PlainTextResponse`, `HTMLResponse`, `RedirectResponse`, `StreamingResponse` with `asyncio.to_thread` sync iterator offloading).
- `shetabpy.http.middleware` & `shetabpy.http.security`: Precomputed onion middleware pipeline (`build_middleware_chain`), `cors_middleware`, `security_headers_middleware`, `body_size_limit_middleware`, and auth/authz extension hooks (`AuthBackend`, `AuthIdentity`, `auth_middleware`, `require_auth`).
- `shetabpy.application.Shetab`: Precomputed pipeline wrapping error handling inside CORS and security headers so error responses also carry configured security/CORS headers.

## 7. Phase 5 Implemented Scope

- `pyproject.toml`: Added optional `[project.optional-dependencies] db` (`sqlalchemy[asyncio]`, `alembic`) while keeping core `shetabpy` dependencies ORM-agnostic.
- `shetabpy.database.interfaces`: Immutable `DatabaseConfig` (`SHETAB_DB_*` env loading, pool settings, `use_null_pool`, `auto_commit`) and `DatabaseAdapter` protocol.
- `shetabpy.database.integration`: `SQLAlchemyDatabase` managing `AsyncEngine` pooling (`StaticPool` for SQLite `:memory:`, `NullPool` when `use_null_pool=True`, configured pool sizing for production DBs), `async_sessionmaker`, lifecycle disposal, and `create_sqlalchemy_providers(...)` wiring `DatabaseConfig`, `SQLAlchemyDatabase`, `AsyncEngine`, `async_sessionmaker`, and request-scoped `AsyncSession` with deterministic rollback/close cleanup.
- `shetabpy.database.transactions`: `transaction(session)` async context manager (top-level or nested savepoint) and typed Pydantic DTO mappers (`map_model`, `map_models`).
- `shetabpy.database.alembic`: `build_alembic_config`, portable relative-path `render_alembic_env_template`, `upgrade_head`, and `downgrade`.

## 8. Phase 6 Implemented Scope

- `shetabpy.typescript.generator`: Recursive model/enum collector (handling nested models, self-referential recursive models, `Enum`s, `Literal`s, nullable/optional fields, tuples, `Record<K, V>`, and union arrays) emitting `export enum`, `export interface`, and `export interface ApiRoutes`.
- `shetabpy.typescript.schemas`: Static OpenAPI `3.1.0` JSON generator (`generate_openapi_schema`, `render_openapi_json`) lifting Pydantic `$defs` into `components.schemas` and capturing path/query/header/cookie parameters, JSON/form request bodies, and typed responses.
- `shetabpy.core.compiler` & `shetabpy.cli.main`: `shetabpy generate types` (`--output`, `--openapi`, `--no-openapi`, rejecting absolute paths) and `shetabpy build` emitting `.shetab/compiled_app.py`, `.shetab/manifest.json`, `.shetab/types.ts`, and `.shetab/openapi.json`.

## 9. Phase 7 Implemented Scope (Foundation Complete)

- `shetabpy.deployment.shutdown`: `ShutdownController` with active request tracking, 503 draining middleware (preserving `/healthz` and `/readyz` bypass), and bounded `drain(timeout)` waiting.
- `shetabpy.deployment.health`: `HealthRegistry` (sync/async readiness checks) and `create_health_router(...)` exposing `/healthz` (200) and `/readyz` (200 / 503 when checks fail or draining).
- `shetabpy.deployment.adapters`: `RuntimeProfile`, `PersistentWorkerAdapter` (single- and multi-worker Uvicorn execution), and `EphemeralAdapter` (cold-start ASGI & AWS Lambda HTTP API v2 event execution) running the exact same compiled application.
- `shetabpy.cli.main`: Added `shetabpy dev`, `shetabpy start` (`--mode persistent|ephemeral`, `--workers`), and `shetabpy new <project>` scaffolding.
- `examples/production_app.py`, `examples/docker/Dockerfile`, `examples/docker/docker-compose.yml`, and `benchmarks/bench_asgi.py` (reproducible ASGI microbenchmarks).
