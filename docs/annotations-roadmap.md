# Declarative Annotations & Decorators Roadmap

**Branch:** `feat/annotations`  
**Goal:** Expand ShetabPy's metadata-only decorator and typed parameter-binding surface with high-leverage, AOT-compilable annotations (auth, route middleware, env-switchable server-side `@Cache`, HTTP `@CacheControl`, rate limiting, CSRF, env-switchable `UploadedFile` + S3-compatible object storage, API versioning, OpenAPI extras, and optional DB/lifecycle ergonomics) — while keeping runtime overhead near zero, scaling cleanly from a 500MB/1-vCPU VPS to Kubernetes / AWS S3 / Cloudflare R2 via `.env`, preserving strict Pyright typing, avoiding decorator soup, and maintaining zero global mutable state.

---

## 1. Locked-In Architectural Decisions

| Topic | Decision |
|---|---|
| **Metadata-Only & Zero Global State** | All new decorators attach frozen dataclasses via dunder attributes (`__shetab_auth_meta__`, `__shetab_cache_meta__`, `__shetab_server_cache_meta__`, `__shetab_middleware_meta__`, `__shetab_rate_limit_meta__`, `__shetab_csrf_meta__`, `__shetab_header_meta__`, `__shetab_version_meta__`, `__shetab_lifecycle_meta__`, `__shetab_tx_meta__`) without mutating module globals. Stateful backends (`CacheBackend`, `StorageBackend`, `RateLimitBackend`, `CSRFConfig`, `AuthBackend`) remain instance-scoped on `Shetab`, with `CacheBackend` and `StorageBackend` auto-registered in `DIContainer`. |
| **Zero-Code-Change Cache Scaling (`VPS -> Kubernetes`)** | `CacheConfig` (`env_prefix="SHETAB_CACHE_"`) selects the backend purely via `.env`: `SHETAB_CACHE_BACKEND=filesystem` (default — zero external daemon, tiny RAM footprint, atomic writes, bounded disk size, shared across multi-worker processes on a 500MB/1-vCPU VPS), `memory` (bounded LRU in-process), `redis` (optional `shetabpy[redis]` extra `redis>=5.2,<7` for multi-pod Kubernetes), `noop`, or any `"pkg.module:factory"` custom backend entrypoint. `CacheBackend` is auto-registered in `DIContainer`. |
| **Zero-Code-Change Rate Limiting (`VPS -> Kubernetes`)** | `RateLimitConfig` (`env_prefix="SHETAB_RATE_LIMIT_"`) mirrors `CacheConfig` so traffic protection scales via `.env` with zero code changes: `SHETAB_RATE_LIMIT_BACKEND=cache` (default — inherits `SHETAB_CACHE_BACKEND` with an isolated `shetab:rl:` key prefix so `cache.clear()` never wipes counters), `memory` (zero disk I/O, bounded LRU for 1-worker 500MB VPS), `filesystem` (shared across multi-worker VPS processes), `redis` (dedicated Redis URL/DB for multi-pod Kubernetes isolation), `noop` / `SHETAB_RATE_LIMIT_ENABLED=false` (env kill-switch for local dev/load testing), or `"pkg.module:factory"`, with `max_entries=50_000` and `fail_open=True`. |
| **Zero-Code-Change File Storage Scaling (`VPS -> AWS S3 / Cloudflare R2`)** | `StorageConfig` (`env_prefix="SHETAB_STORAGE_"`) selects the object storage driver purely via `.env`: `SHETAB_STORAGE_BACKEND=filesystem` (default — stdlib-only, atomic writes, path-traversal proof, low RAM footprint for a 500MB/1-vCPU VPS), `memory` (in-process store for tests), `s3` (S3-compatible via optional `shetabpy[s3]` extra `boto3>=1.35,<2` offloaded via `asyncio.to_thread` — works with AWS S3, Cloudflare R2 via `endpoint_url` + `region="auto"`, MinIO via `force_path_style=True`, DigitalOcean Spaces, Backblaze B2, and Kubernetes IAM/IRSA without static keys), or any `"pkg.module:factory"` custom backend entrypoint. `UploadedFile` streams directly to `StorageBackend` (`await file.save(storage, ...)` / `await storage.put(...)`) without buffering large files in RAM. |
| **AOT Compilation Parity** | Every route and controller annotation must compile identically into both in-memory `compile_registry(...)` and generated `.shetab/compiled_app.py` (recording metadata in `.shetab/manifest.json` with project-relative POSIX paths only). |
| **No Decorator Soup (Kwargs vs. Decorators)** | Keep single-value route descriptors as kwargs on `@GET`/`@POST`/`@PUT`/`@PATCH`/`@DELETE`/`@route`/`@Controller`/`Router` (`status_code=`, `tags=`, `summary=`, `description=`, `deprecated=`, `version=`, `include_in_schema=`, `responses=`) instead of stacking separate `@HttpCode`, `@ApiTags`, `@ApiOperation`, `@Deprecated`, `@ApiExclude`, or `@ApiResponse` decorators. |
| **Security Single Source of Truth** | `@Authorize(scopes=...)` enforces auth at runtime *and* auto-generates OpenAPI 3.1 `securitySchemes` + per-operation `security` entries — eliminating manual `@ApiBearerAuth`. Use a single `@Public` opt-out instead of redundant `PublicAccess` / `PublicRoute` / `PermitAll`. |
| **Single HTTP Caching Primitive** | Consolidate `HttpCache`, `BrowserCache`, `NetworkCache`, and `CacheControl` into one strictly validated `@CacheControl(...)` decorator whose `cache-control` header bytes are pre-encoded at compile time. |
| **Safe Client IP Resolution** | Expose `Request.client_ip` backed by explicit `trusted_proxies` on `ShetabConfig` instead of a magic `ClientIp` marker (never trust raw `X-Forwarded-For` headers blindly). |
| **Optional Extras & ORM-Agnostic Core** | Core `pyproject.toml` dependencies stay minimal; `filesystem` and `memory` cache/storage backends use Python stdlib only. `@Transactional` lives strictly inside the optional `shetabpy[db]` extra, Redis caching lives in `shetabpy[redis]` (`redis>=5.2,<7`), and S3-compatible object storage lives in `shetabpy[s3]` (`boto3>=1.35,<2`) so core `shetabpy` never imports SQLAlchemy, Redis, or Boto3 unless configured. |
| **No Circular Intra-Package Imports** | Shared immutable metadata dataclasses live in `src/shetabpy/core/metadata.py` (or leaf modules) so `tests/architecture/test_architecture.py` DAG checks always pass. |
| **Intentionally Skipped (Redundant / Anti-Pythonic)** | `Param`, `Body`, `Validate` (already inferred/validated via signatures & Pydantic `TypeAdapter`); `Expose`, `Exclude`, `Groups` (use explicit Pydantic DTO models so `.shetab/types.ts` and OpenAPI stay exact); `Intercept` (overlaps with `@Middleware`); `Produces` / `Consumes` (inferred from `render=`, return types, `Form`, `UploadedFile`); `Sensitive` (use Pydantic `SecretStr` + existing `shetabpy.logging.redact_mapping`); `Bind` (already `@Service(provides=...)` / `@Provider(provides=...)`). |
| **Explicitly Deferred (Wait for Underlying Subsystem)** | `@Audit` (needs `AuditBackend` protocol), `@Listen` (needs typed in-process event bus), `@Schedule` (unsafe across multi-worker Uvicorn / `EphemeralAdapter` without distributed locking or a dedicated worker runner), `@Broadcast` / `@MessagePattern` (needs WebSockets/SSE or message broker integration). |

---

## 2. Target Module & Public API Layout

```text
src/shetabpy/
├── cache/
│   ├── __init__.py          # Public exports: Cache, CacheConfig, CacheBackend, FilesystemCacheBackend,
│   │                        # InMemoryCacheBackend, RedisCacheBackend, create_cache_backend
│   ├── interfaces.py        # CacheConfig (SHETAB_CACHE_*), CacheBackend protocol (get/set/delete/incr/ping)
│   ├── filesystem.py        # Atomic, bounded, 2-level sharded, TTL-aware disk cache (500MB VPS default)
│   ├── memory.py            # Bounded LRU in-process cache backend (zero disk I/O, ideal for tests/ephemeral)
│   ├── redis.py             # Optional redis.asyncio backend (shetabpy[redis] extra for Kubernetes)
│   ├── factory.py           # Env-driven backend factory (filesystem|memory|redis|noop|pkg.mod:factory)
│   └── decorators.py        # Metadata-only @Cache decorator + single-flight stampede protection
├── core/
│   ├── metadata.py          # ResponseSpec, AuthMetadata, CacheControlMetadata, ServerCacheMetadata,
│   │                        # ResponseHeaderMetadata, RateLimitMetadata, CsrfMetadata, LifecycleHookMetadata, VersionMetadata
│   ├── discovery.py         # Extended _SHETAB_DECORATOR_NAMES + @OnBoot/@OnShutdown discovery
│   ├── compiler.py          # Pre-baked route middleware chains, auth guards, server cache & stampede wrapper,
│   │                        # pre-encoded cache/header bytes, rate-limit/CSRF hooks, multipart binding, transactional wrapper, lifecycle wiring
│   └── lifecycle.py         # @OnBoot, @OnShutdown metadata decorators
├── routing/
│   ├── decorators.py        # @Version, version=/include_in_schema=/responses= kwargs; route decorator wiring
│   ├── router.py            # version=, include_in_schema=, responses=, router-level auth/middleware support
│   └── registry.py          # Controller + route metadata merging & validation, Query(alias=...), UploadedFile binding
├── http/
│   ├── params.py            # Query, Header, Cookie, Form Annotated markers
│   ├── multipart.py         # UploadedFile + raw ASGI streaming multipart/form-data parser
│   ├── rate_limit.py        # RateLimitConfig (SHETAB_RATE_LIMIT_*), RateLimitBackend protocol, create_rate_limit_backend,
│   │                        # CacheRateLimitBackend, InMemoryRateLimitBackend, @RateLimit
│   ├── csrf.py              # CSRFConfig, double-submit CSRF middleware, @Csrf, @CsrfExempt
│   ├── security.py          # @Authorize, @Public, AuthBackend integration
│   └── request.py           # Request.client_ip with trusted_proxies resolution
├── database/
│   └── transactions.py      # @Transactional optional [db] decorator wrapping Inject[AsyncSession]
├── storage/
│   ├── __init__.py          # Public exports: StorageConfig, StorageBackend, StoredObject,
│   │                        # FilesystemStorageBackend, InMemoryStorageBackend, S3StorageBackend, create_storage_backend
│   ├── interfaces.py        # StorageConfig (SHETAB_STORAGE_*), StoredObject, StorageBackend protocol
│   ├── filesystem.py        # Atomic, path-traversal-proof local disk storage (500MB VPS default)
│   ├── memory.py            # In-memory storage backend (for isolated unit/integration tests)
│   ├── s3.py                # Optional S3-compatible backend (AWS S3, Cloudflare R2, MinIO via shetabpy[s3])
│   └── factory.py           # Env-driven storage factory (filesystem|memory|s3|pkg.mod:factory)
└── typescript/
    ├── schemas.py           # include_in_schema, multi-status responses, auto securitySchemes, multipart schemas
    └── generator.py         # TypeScript contract alignment for versioned & excluded routes
```

### Summary of New Public Symbols

| Symbol | Kind | Purpose |
|---|---|---|
| `@Version("v1")` / `version=` | Decorator & kwarg | API URI versioning (`/v1/...`) on controllers, routers, and routes |
| `include_in_schema=` / `responses=` | Route/Controller/Router kwargs | OpenAPI 3.1 visibility toggle and extra status-code response schemas |
| `Query(alias=...)` | `Annotated` marker | Optional query alias/validation marker (preserves default scalar inference) |
| `@Authorize(scopes=...)` | Decorator (class/fn) | Declarative auth & scope enforcement + automatic OpenAPI security docs |
| `@Public` | Decorator (class/fn) | Explicit auth opt-out under `@Controller` `@Authorize` or default-deny auth |
| `@UseMiddleware(...)` / `middlewares=` | Decorator (class/fn) & kwarg | Route/controller-scoped ASGI middleware composed once at build time (preserves `Middleware` type alias) |
| `@Cache(...)` | Decorator (route/service) | Env-switchable server-side caching (`filesystem` -> `redis`/custom) with stampede protection |
| `CacheConfig` / `CacheBackend` | Config & Protocol | `SHETAB_CACHE_*` settings & pluggable backend interface (`Inject[CacheBackend]`) |
| `@CacheControl(...)` | Decorator (fn) | Validated RFC 9111 `Cache-Control` directives pre-encoded at compile time |
| `@ResponseHeader(name, value)` | Stackable decorator (fn) | Compile-time validated static response headers (`setdefault` merge) |
| `@RateLimit(...)` / `RateLimitConfig` / `RateLimitBackend` | Decorator, Config & Protocol | `SHETAB_RATE_LIMIT_*` env-switchable rate limiting (`cache` -> `memory`/`filesystem`/`redis`, `Inject[RateLimitBackend]`) + `429` headers |
| `@Csrf` / `@CsrfExempt` | Decorators (class/fn) | Per-route/controller CSRF protection & opt-out with `CSRFConfig` |
| `UploadedFile` / `File(...)` | Parameter type & marker | Raw ASGI streaming multipart file upload binding (`filename`, `read()`, `save()`, chunks) + constraints |
| `StorageConfig` / `StorageBackend` / `StoredObject` | Config, Protocol & Result | `SHETAB_STORAGE_*` env-switchable file storage (`filesystem` -> AWS S3 / Cloudflare R2, `Inject[StorageBackend]`) |
| `@Transactional` | Decorator (`[db]` extra) | Automatic `transaction(session)` wrapping for `Inject[AsyncSession]` handlers/services |
| `@OnBoot` / `@OnShutdown` | Lifecycle decorators | Auto-discovered startup/shutdown hooks wired into `LifecycleManager` |

---

## 3. Phased Implementation Plan

### Phase 1 — Metadata Foundation, API Versioning, `Query` Alias & OpenAPI Extras *(Completed)*

**Goal:** Establish the extended immutable metadata structures, API URI versioning, optional `Query(alias=...)` binding, and OpenAPI schema controls with zero runtime overhead.

- [x] **Metadata Extensions (`src/shetabpy/core/metadata.py`):**
  - Add immutable `VersionMetadata`, `ResponseSpec` (status code + model/type + optional description), and extend `RouteMetadata`, `ControllerMetadata`, and `RouteDefinition` with `version`, `include_in_schema: bool = True`, and `responses: tuple[ResponseSpec, ...] = ()`.
- [x] **API Versioning (`src/shetabpy/routing/decorators.py`, `src/shetabpy/routing/router.py`, `src/shetabpy/routing/registry.py`):**
  - Support `version: str | None = None` on `@Controller`, `Router`, and route decorators plus optional `@Version("v1")` decorator.
  - Normalize version prefixes cleanly (e.g., `"1"` or `"v1"` -> `/v1/...` according to explicit normalization rules), preserve structural conflict detection (`DuplicateRouteError`), and verify route-level overrides against controller/router versions.
- [x] **Optional `Query(alias=...)` Marker (`src/shetabpy/http/params.py`, `src/shetabpy/routing/registry.py`, `src/shetabpy/core/compiler.py`):**
  - Add `@dataclass(frozen=True, slots=True) class Query` supporting `alias: str | None = None` via `Annotated[T, Query(alias="page-size")]`.
  - Keep plain scalar query parameters working identically with zero boilerplate when `Query` is omitted.
- [x] **OpenAPI Extras & Manifest (`src/shetabpy/typescript/schemas.py`, `src/shetabpy/typescript/generator.py`, `src/shetabpy/core/compiler.py`, `src/shetabpy/cli/main.py`):**
  - Respect `include_in_schema=False` in `.shetab/openapi.json` (and optionally `types.ts` contracts).
  - Emit additional status-code response schemas from `responses={404: ErrorResponse, ...}` lifting `$defs` into `components.schemas`.
  - Record version and schema visibility metadata in `.shetab/manifest.json` and display versioned paths cleanly in `shetabpy routes`.
- [x] **Tests:** Unit + integration tests for `@Version` / `version=`, `Query(alias=...)` parsing & validation, `include_in_schema=False`, `responses={...}` OpenAPI output, duplicate versioned route detection, and `.shetab/compiled_app.py` parity.

---

### Phase 2 — Declarative Auth (`@Authorize`, `@Public`) & Route/Controller `@UseMiddleware` *(Completed)*

**Goal:** Eliminate boilerplate `require_auth()` calls and enable per-controller/per-route ASGI middleware pre-baked at compile time.

- [x] **Auth Metadata & Precedence (`src/shetabpy/http/security.py`, `src/shetabpy/core/metadata.py`, `src/shetabpy/routing/registry.py`):**
  - Add `@Authorize(scopes: Sequence[str] = (), *, www_authenticate: str | None = None)` and `@Public` metadata-only decorators usable on both `@Controller` classes and route handlers (plus optional `require_auth_by_default: bool = False` on `Shetab` / `ShetabConfig`).
  - Enforce deterministic precedence: applying both `@Authorize` and `@Public` on the exact same symbol raises `RouteValidationError`; method-level `@Public` overrides controller-level `@Authorize` and app-level default-deny; method-level `@Authorize` merges scopes with controller-level `@Authorize`.
- [x] **Route/Controller `@UseMiddleware` (`src/shetabpy/http/middleware.py`, `src/shetabpy/routing/decorators.py`, `src/shetabpy/routing/router.py`):**
  - Add `@UseMiddleware(*middlewares: Middleware)` (preserving existing `Middleware` type alias) and `middlewares=` kwargs usable on `@Controller` classes and route handlers, plus router-level `middlewares=` / `auth=` / `public=` support.
  - Pre-compose the middleware chain once at build time (`app -> router -> controller -> route -> handler`) with zero per-request chain reconstruction.
- [x] **Compiler & OpenAPI Integration (`src/shetabpy/core/compiler.py`, `src/shetabpy/typescript/schemas.py`):**
  - Bake auth enforcement and middleware wrapping directly into both `compile_registry` and generated `.shetab/compiled_app.py` (including HTML error page compatibility on `401`/`403` for HTML render modes).
  - Auto-generate OpenAPI 3.1 `components.securitySchemes` and per-operation `security` requirements from `@Authorize` (omitting security on `@Public` routes).
- [x] **Tests:** Precedence & conflict tests, scope merging, `401`/`403` JSON vs. HTML error pages, middleware execution ordering, AOT `.shetab/compiled_app.py` parity, and OpenAPI security schema verification.

---

### Phase 3 — Pluggable Env-Driven Caching (`@Cache`), HTTP Caching (`@CacheControl`) & Static Headers (`@ResponseHeader`) *(Completed)*

**Goal:** Deliver an env-switchable server-side cache (`filesystem` default for 500MB/1-vCPU VPS -> `redis` or any custom backend for Kubernetes with zero code changes) alongside zero-overhead, compile-time validated HTTP response headers across all rendering modes.

- [x] **Packaging & Env Config (`pyproject.toml`, `src/shetabpy/cache/interfaces.py`, `src/shetabpy/cache/factory.py`):**
  - Add optional `redis = ["redis>=5.2,<7"]` extra in `pyproject.toml` (core `dependencies` stay minimal; `filesystem` and `memory` backends use Python stdlib only).
  - Implement `CacheConfig(BaseSettings)` (`env_prefix="SHETAB_CACHE_"`: `backend="filesystem"`, `dir=".shetab/cache"`, `url=None`, `key_prefix="shetab:"`, `default_ttl=300`, `max_bytes=104_857_600`, `max_entries=10_000`, `socket_timeout=2.0`, `fail_open=True`).
  - Implement `CacheBackend` protocol (`get`, `set`, `delete`, `incr`, `clear`, `startup`, `shutdown`, `ping`) and `create_cache_backend(config)` supporting `"filesystem"`, `"memory"`, `"redis"`, `"noop"`, and arbitrary `"module.path:factory"` custom backends.
  - Wire `CacheBackend` lifecycle into `Shetab`'s `LifecycleManager` (`startup`/`shutdown`), auto-register it in `DIContainer` for `Inject[CacheBackend]`, and expose optional `/readyz` health integration.
- [x] **Built-in Backends (`src/shetabpy/cache/filesystem.py`, `memory.py`, `redis.py`):**
  - `FilesystemCacheBackend` (default): SHA-256 2-level sharded filenames (path-traversal proof), compact binary envelope with TTL header, atomic write via temp file + `os.replace` (Windows + POSIX safe across multi-worker processes), `asyncio.to_thread` non-blocking I/O, bounded `max_bytes` / `max_entries` eviction so a 500MB VPS never runs out of disk or RAM, plus atomic `incr(...)` counter support.
  - `InMemoryCacheBackend`: bounded LRU + TTL in-process store for unit tests and ephemeral single-worker workloads.
  - `RedisCacheBackend`: lazy-imported `redis.asyncio` client (raises clear `ConfigurationError` if `SHETAB_CACHE_BACKEND=redis` without `shetabpy[redis]`), atomic `INCR` + TTL script, and connection pool teardown on shutdown.
- [x] **`@Cache` Decorator & Single-Flight Protection (`src/shetabpy/cache/decorators.py`, `src/shetabpy/core/compiler.py`):**
  - Metadata-only `@Cache(ttl=None, *, key=None, vary=(), namespace=None, condition=None)` usable on route handlers (caches serialized response bytes/status/headers across JSON, HTML, Template, and React SSR) and `@Service` async methods.
  - Built-in single-flight stampede coalescing per cache key so burst traffic on a 1-vCPU VPS executes the origin once instead of `N` times.
  - `fail_open=True` resilience (logs warning and falls through to origin if Redis/disk transiently fails) + AOT `.shetab/compiled_app.py` parity.
- [x] **`@CacheControl` Decorator (`src/shetabpy/core/metadata.py`, `src/shetabpy/routing/decorators.py`):**
  - Support RFC 9111 directives: `max_age`, `s_maxage`, `public`, `private`, `no_cache`, `no_store`, `must_revalidate`, `proxy_revalidate`, `immutable`, `stale_while_revalidate`, `stale_if_error`.
  - Validate mutually exclusive/invalid configurations at decoration/compile time (e.g., `public=True` with `private=True`, negative durations, CR/LF injection) raising `RouteValidationError`.
  - Pre-encode the `b"cache-control"` header value bytes once at compile time.
- [x] **`@ResponseHeader` Decorator (`src/shetabpy/core/metadata.py`, `src/shetabpy/routing/decorators.py`):**
  - Stackable `@ResponseHeader(name: str, value: str)` usable on controllers and routes, validating header names/values against CR/LF/NUL injection at decoration time and pre-encoding `(name_bytes, value_bytes)`.
- [x] **Response Header Injection (`src/shetabpy/core/compiler.py`, `src/shetabpy/application.py`):**
  - Apply pre-encoded headers on `http.response.start` using `setdefault` semantics so explicit `Response` headers returned by a handler always take precedence.
  - Ensure consistent behavior across `"json"`, `"python"`, `"template"`, `"react"`, and `"ssg"` routes (including `HEAD` requests).
- [x] **Tests & `.env.example`:** Document `SHETAB_CACHE_*` in `.env.example`; add tests for `FilesystemCacheBackend` (atomic concurrent writes, TTL expiry, `max_bytes` eviction, multi-worker/process sharing, `incr`), `InMemoryCacheBackend`, `RedisCacheBackend` (mocked + clear missing-extra `ConfigurationError`), env-only backend switching (`SHETAB_CACHE_BACKEND=filesystem|memory|redis|noop|custom`), `Inject[CacheBackend]`, `@Cache` stampede coalescing & `fail_open`, verification that core Python-only apps never import `redis`, plus `@CacheControl` / `@ResponseHeader` directive serialization, invalid directive rejection, override precedence, multi-mode rendering + SSG compatibility, and AOT parity.

---

### Phase 4 — Rate Limiting (`@RateLimit`), Safe `Request.client_ip` & CSRF (`@Csrf` / `@CsrfExempt`) *(Completed)*

**Goal:** Add production-grade traffic protection and form/SSR CSRF security with instance-isolated backends and safe proxy handling.

- [x] **Trusted-Proxy Client IP (`src/shetabpy/config.py`, `src/shetabpy/http/request.py`):**
  - Add `trusted_proxies: tuple[str, ...] = ()` (IPs/CIDRs) to `ShetabConfig`.
  - Implement `Request.client_ip` returning `scope["client"][0]` by default, and parsing `X-Forwarded-For` / `Forwarded` right-to-left only when the immediate peer IP matches `trusted_proxies`.
- [x] **Rate Limiting (`src/shetabpy/http/rate_limit.py`, `src/shetabpy/core/compiler.py`, `src/shetabpy/application.py`):**
  - Implement `RateLimitConfig(BaseSettings)` (`env_prefix="SHETAB_RATE_LIMIT_"`: `backend="cache"`, `enabled=True`, `key_prefix="shetab:rl:"`, `dir=".shetab/ratelimit"`, `url=None`, `max_entries=50_000`, `fail_open=True`).
  - Define `RateLimitBackend` protocol (async `check_and_increment(...) -> RateLimitDecision`, `startup`, `shutdown`, `ping`) and `create_rate_limit_backend(config, cache_backend=...)` supporting `"cache"` (default, delegating to `CacheBackend` with isolated `key_prefix`), `"memory"` (zero disk I/O bounded LRU), `"filesystem"` (multi-worker VPS disk store), `"redis"` (dedicated `redis.asyncio` URL/DB via `shetabpy[redis]`), `"noop"`, and `"module.path:factory"`, plus `Shetab(rate_limit_backend=...)`.
  - Wire dedicated `RateLimitBackend` lifecycle into `LifecycleManager` (`startup`/`shutdown`) and auto-register it in `DIContainer` for `Inject[RateLimitBackend]`.
  - Implement `@RateLimit(requests: int, window_seconds: int, *, key: Literal["ip", "user"] | Callable[[Request], str] = "ip", scope_name: str | None = None)` usable on controllers and routes.
  - Emit `429 Too Many Requests` (JSON or HTML error page per route render mode) with `Retry-After`, `X-RateLimit-Limit`, `X-RateLimit-Remaining`, and `X-RateLimit-Reset` headers.
- [x] **CSRF Protection (`src/shetabpy/http/csrf.py`, `src/shetabpy/application.py`, `src/shetabpy/core/compiler.py`):**
  - Implement `CSRFConfig` (cookie name, header name, form field name, cookie `SameSite`/`Secure`/`HttpOnly` options, exempt methods) on `Shetab`.
  - Add `@Csrf` and `@CsrfExempt` decorators for routes/controllers, enforcing constant-time token comparison on unsafe methods (`POST`, `PUT`, `PATCH`, `DELETE`) with `403` error handling and `Form` / header integration.
- [x] **Tests & `.env.example`:** Document `SHETAB_TRUSTED_PROXIES` and `SHETAB_RATE_LIMIT_*` in `.env.example`; add tests for proxy IP spoofing vs. trusted-proxy resolution, window expiration, per-IP & per-user keys, env-only backend switching (`SHETAB_RATE_LIMIT_BACKEND=cache|memory|filesystem|redis|noop|custom`), `SHETAB_RATE_LIMIT_ENABLED=false` kill-switch, `fail_open=True`, dedicated Redis URL isolation, `Inject[RateLimitBackend]`, `429` headers & HTML/JSON error formatting, CSRF valid/missing/mismatched tokens, `@CsrfExempt`, instance isolation, and AOT parity.

---

### Phase 5 — Multipart File Uploads (`UploadedFile`) & Env-Switchable S3-Compatible Storage *(Completed)*

**Goal:** Support streaming `multipart/form-data` file uploads natively on raw ASGI 3.0 (no Starlette dependency) paired with an env-switchable object storage layer that starts on `filesystem` (500MB/1-vCPU VPS) and switches to AWS S3, Cloudflare R2, MinIO, or custom providers via `.env` with zero code changes.

- [x] **Packaging & Env Config (`pyproject.toml`, `src/shetabpy/storage/interfaces.py`, `src/shetabpy/storage/factory.py`):**
  - Add optional `s3 = ["boto3>=1.35,<2"]` extra in `pyproject.toml` (core `dependencies` stay minimal; `filesystem` and `memory` storage use Python stdlib only).
  - Implement `StorageConfig(BaseSettings)` (`env_prefix="SHETAB_STORAGE_"`: `backend="filesystem"`, `dir=".shetab/uploads"`, `bucket=None`, `endpoint_url=None`, `region="auto"`, `access_key_id=None`, `secret_access_key: SecretStr | None = None`, `key_prefix=""`, `public_base_url=None`, `force_path_style=False`).
  - Implement `StoredObject` dataclass (`key`, `size`, `content_type`, `etag`, `url`) and `StorageBackend` protocol (`put`, `get`, `stream`, `delete`, `exists`, `url`, `startup`, `shutdown`, `ping`) plus `create_storage_backend(config)` supporting `"filesystem"`, `"memory"`, `"s3"`, and arbitrary `"module.path:factory"` custom backends.
  - Wire `StorageBackend` into `Shetab`'s `LifecycleManager` (`startup`/`shutdown`), auto-register it in `DIContainer` for `Inject[StorageBackend]`, and expose optional `/readyz` health integration.
- [x] **Built-in Storage Backends (`src/shetabpy/storage/filesystem.py`, `memory.py`, `s3.py`):**
  - `FilesystemStorageBackend` (default): canonical path-traversal guards (`Path.resolve().is_relative_to(root)`), atomic writes via temp file + `os.replace` (Windows + POSIX safe), streaming chunk reads/writes via `asyncio.to_thread` (low RAM on a 500MB VPS), and URL generation via `public_base_url`.
  - `InMemoryStorageBackend`: isolated per-app in-memory store for fast unit and integration tests.
  - `S3StorageBackend`: lazy-imported `boto3` client offloaded via `asyncio.to_thread` (raises clear `ConfigurationError` when `SHETAB_STORAGE_BACKEND=s3` without `shetabpy[s3]`), compatible with AWS S3 (including IAM/IRSA), Cloudflare R2 (`endpoint_url` + `region="auto"`), MinIO (`force_path_style=True`), streaming `upload_fileobj` from spooled `UploadedFile` without loading entire files into RAM, and presigned `url(key, expires_in=...)` support.
- [x] **Raw ASGI Multipart Parser (`src/shetabpy/http/multipart.py`):**
  - Implement streaming `multipart/form-data` boundary parser reading directly from ASGI `receive()` without buffering unbounded payloads into RAM.
  - Enforce `ShetabConfig.max_request_body_bytes`, `max_parts`, `max_part_header_bytes`, and spool large file parts to temporary files above a configurable memory threshold with guaranteed cleanup on scope exit.
  - Provide `UploadedFile` (`filename`, `content_type`, `size`, `async def read()`, `async def chunks()`, `async def save(storage, key=..., prefix=...)`, `async def close()`) streaming directly into any `StorageBackend` with safe filename sanitization.
- [x] **Parameter Binding & Validation (`src/shetabpy/http/params.py`, `src/shetabpy/routing/registry.py`, `src/shetabpy/core/compiler.py`):**
  - Support `file: UploadedFile`, `files: list[UploadedFile]`, `file: UploadedFile | None = None`, optional `Annotated[UploadedFile, File(max_bytes=..., allowed_types=...)]` constraints, and mixed `Form` fields + `UploadedFile` parameters.
  - Reject `UploadedFile` on `GET`/`HEAD`/`DELETE` routes or alongside a JSON `BaseModel` body with `RouteValidationError` at compile time.
  - Integrate cleanup into both in-memory compiled handlers and `.shetab/compiled_app.py`.
- [x] **OpenAPI 3.1 Support (`src/shetabpy/typescript/schemas.py`):**
  - Emit `multipart/form-data` requestBody schemas with `format: binary` properties for `UploadedFile` and `array` of `binary` for `list[UploadedFile]`.
- [x] **Tests & `.env.example`:** Document `SHETAB_STORAGE_*` in `.env.example`; add tests for single file, multi-file, optional file, mixed text fields + files, `File(max_bytes=..., allowed_types=...)` validation, oversized payload `413`, malformed boundary `400`, temp-file cleanup on handler exception, `FilesystemStorageBackend` (atomic writes, path-traversal rejection, streaming, delete/exists), `InMemoryStorageBackend`, `S3StorageBackend` (mocked AWS S3 + Cloudflare R2 `endpoint_url` + presigned URL + missing-extra `ConfigurationError`), env-only switching (`SHETAB_STORAGE_BACKEND=filesystem|memory|s3|custom`), `Inject[StorageBackend]`, `UploadedFile.save(...)` streaming, proof that core apps never import `boto3`, OpenAPI schema output, and AOT parity.

---

### Phase 6 — Optional `@Transactional` (`[db]`), `@OnBoot`/`@OnShutdown`, Examples & Documentation *(Completed)*

**Goal:** Deliver ergonomic DB transaction and lifecycle decorators while preserving strict optional-extra boundaries and publishing full documentation.

- [x] **Optional `@Transactional` (`src/shetabpy/database/transactions.py`, `src/shetabpy/core/compiler.py`):**
  - Implement `@Transactional` inside `shetabpy.database` (`[db]` extra) wrapping route handlers or `@Service` async methods in `async with transaction(session):`.
  - Validate at compile time that any `@Transactional` route/method has an `Inject[AsyncSession]` dependency (raising `RouteValidationError` / `DIError` otherwise).
  - Verify `import shetabpy` never imports `sqlalchemy` when `[db]` is unused.
- [x] **Lifecycle Decorators (`src/shetabpy/core/lifecycle.py`, `src/shetabpy/core/discovery.py`, `src/shetabpy/core/compiler.py`, `src/shetabpy/application.py`):**
  - Implement metadata-only `@OnBoot` and `@OnShutdown` decorators (with optional `order: int = 0`).
  - Extend AST-filtered discovery and AOT `.shetab/compiled_app.py` codegen so auto-discovered startup/shutdown hooks register deterministically on `LifecycleManager` without module-level `app` imports.
- [x] **Examples, Documentation & Agent Skills:**
  - Add `examples/annotations_app.py` (or update existing examples) demonstrating versioning, `@Authorize`/`@Public`, `@Middleware`, `@Cache` (showing zero-code env switching between `filesystem` and `redis`), `@CacheControl`, `@RateLimit`, `@Csrf`, `UploadedFile` + `StorageBackend` (`SHETAB_STORAGE_*` switching between `filesystem`, AWS S3, and Cloudflare R2), and `@Transactional`.
  - Create `docs/annotations.md` documenting all annotations, precedence rules, env-driven cache (`SHETAB_CACHE_*`) and storage (`SHETAB_STORAGE_*`) scaling, skipped/deferred design rationale, and AOT behavior.
  - Update `README.md` and `src/shetabpy/cli/skills.py` only after every phase passes verification.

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
- Core Python-only test suite passes with `[db]`, `[redis]`, `[s3]`, `[templates]`, `[images]`, and `node`/`vite` unavailable or disabled.
- All generated `.shetab/` artifacts remain project-relative POSIX paths (Windows + POSIX portable).
