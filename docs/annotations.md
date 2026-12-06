# Declarative Annotations, Security, Caching & Storage Guide

ShetabPy uses **metadata-only decorators** and **`typing.Annotated` parameter markers** that attach frozen dataclasses via dunder attributes—with **zero global mutable state** and **full AOT parity** between in-memory `Shetab(...)` apps and `.shetab/compiled_app.py`.

---

## 1. Quick Reference

| Symbol | Target | Purpose |
|---|---|---|
| `@Version("v1")` / `version=` | Controller / Router / Route | URI version prefixing (`/v1/...`) |
| `Query(alias=...)`, `Header(...)`, `Cookie(...)`, `Form(...)` | Parameter (`Annotated[...]`) | Typed parameter binding, aliases & form models/fields |
| `include_in_schema=`, `responses=` | Route / Controller / Router | OpenAPI 3.1 visibility & multi-status response schemas |
| `@Authorize(scopes=...)`, `@Public` | Controller / Route / Router | Declarative auth, scope merging, and OpenAPI `securitySchemes` |
| `@UseMiddleware(...)`, `middlewares=` | Controller / Route / Router | Per-route/controller ASGI middleware pre-composed at build time |
| `@Cache(...)` | Route / `@Service` async method | Env-switchable server-side caching (`filesystem` -> `redis`) + single-flight |
| `@CacheControl(...)` | Route / Controller | Compile-time validated RFC 9111 `Cache-Control` bytes |
| `@ResponseHeader(name, value)` | Route / Controller (stackable) | Static response headers applied with `setdefault` semantics |
| `@RateLimit(requests, window_seconds, ...)` | Route / Controller | Env-switchable rate limiting (`cache`/`memory`/`filesystem`/`redis`) + `429` headers |
| `@Csrf`, `@CsrfExempt` | Route / Controller | Per-route CSRF enforcement or opt-out with `CSRFConfig` |
| `UploadedFile`, `File(...)` | Parameter / `Annotated[...]` | Raw ASGI streaming `multipart/form-data` uploads + size/MIME constraints |
| `StorageConfig`, `StorageBackend` | DI (`Inject[StorageBackend]`) | Env-switchable object storage (`filesystem` -> AWS S3 / Cloudflare R2 / MinIO) |
| `@Transactional` (`shetabpy.database`) | Async Route / `@Service` method | Automatic `async with transaction(session):` wrapping (`[db]` extra) |
| `@OnBoot(order=0)`, `@OnShutdown(order=0)` | Module-level sync/async fn | Auto-discovered deterministic startup/shutdown hooks |

---

## 2. Routing, Versioning & OpenAPI Extras

- **API Versioning (`@Version` / `version=`):** Normalize `"1"` or `"v1"` into `/v1/...`. Precedence: route > controller > router. Conflicting `@Version(...)` and `version=` on the same symbol raises `RouteValidationError`.
- **No Decorator Soup:** Single-value OpenAPI/route properties stay kwargs on `@GET`/`@POST`/`@Controller`/`Router`: `status_code=`, `tags=`, `summary=`, `description=`, `deprecated=`, `version=`, `include_in_schema=`, and `responses={404: ErrorResponse}`.
- **`Query(alias=...)`:** Keep plain scalar query parameters (`page: int = 1`) zero-boilerplate; use `Annotated[int, Query(alias="page-size")]` when the HTTP wire name is not a valid Python identifier.
- **`include_in_schema=False`:** Excludes internal routes from `.shetab/openapi.json` and `.shetab/types.ts` while keeping them compiled and routable.

---

## 3. Declarative Auth (`@Authorize`, `@Public`) & `@UseMiddleware`

Attach an `AuthBackend` via `auth_middleware(backend)` on `Shetab(...)`, then protect endpoints declaratively:

- **Precedence:**
  1. Applying both `@Authorize` and `@Public` on the exact same symbol raises `RouteValidationError`.
  2. Method-level `@Public` overrides controller-level `@Authorize`, router `auth=`, and `ShetabConfig(require_auth_by_default=True)`.
  3. Method-level `@Authorize(scopes=...)` merges scopes with controller/router `@Authorize` (preserving order and deduplicating).
  4. `@Authorize` automatically populates OpenAPI 3.1 `components.securitySchemes` and operation `security` (including `401`/`403` responses).
- **Route/Controller Middleware:** `@UseMiddleware(*middlewares)` and `middlewares=` compose `app -> router -> controller -> route -> handler` once at build time.

---

## 4. Zero-Code Environment Scaling (`VPS -> Kubernetes / S3 / R2`)

ShetabPy defaults to **stdlib-only local disk/memory backends** tailored for a 500MB/1-vCPU VPS, and scales horizontally by changing `.env`—no application code changes required:

### 4.1 Server-Side Caching (`@Cache`, `CacheConfig`, `SHETAB_CACHE_*`)
- `SHETAB_CACHE_BACKEND=filesystem` *(default)*: 2-level SHA-256 sharded disk cache with atomic temp-file writes and `max_bytes` / `max_entries` LRU eviction.
- `SHETAB_CACHE_BACKEND=memory`: bounded LRU in-process cache (tests / single-worker).
- `SHETAB_CACHE_BACKEND=redis`: lazy-imported `redis.asyncio` (`uv add "shetabpy[redis]"` + `SHETAB_CACHE_URL=redis://...`) for multi-pod Kubernetes.
- `SHETAB_CACHE_BACKEND=noop` or `"pkg.module:factory"` for custom backends.
- `@Cache(ttl=..., key=..., vary=..., namespace=..., condition=...)` includes per-key `SingleFlight` stampede protection and `fail_open=True` resilience across JSON, HTML, Template, React SSR, and `@Service` async methods.
- `CacheBackend` is auto-registered in `DIContainer` (`Inject[CacheBackend]`).

### 4.2 HTTP Caching & Static Headers (`@CacheControl`, `@ResponseHeader`)
- `@CacheControl(public=True, max_age=60, stale_while_revalidate=300)` validates RFC 9111 directives at decoration time and pre-encodes header bytes at compile time.
- Stackable `@ResponseHeader("X-Frame-Options", "DENY")` pre-encodes static headers and applies them via `setdefault` semantics so explicit `Response` headers returned by a handler always win.

### 4.3 Rate Limiting (`@RateLimit`, `RateLimitConfig`, `SHETAB_RATE_LIMIT_*`) & `Request.client_ip`
- `Request.client_ip` ignores spoofed `X-Forwarded-For` / `Forwarded` headers unless the immediate TCP peer matches `ShetabConfig.trusted_proxies` (`SHETAB_TRUSTED_PROXIES`), parsing right-to-left.
- `@RateLimit(requests, window_seconds, key="ip" | "user" | callable, scope_name=...)` emits `429 Too Many Requests` with `Retry-After`, `X-RateLimit-Limit`, `X-RateLimit-Remaining`, and `X-RateLimit-Reset`.
- `SHETAB_RATE_LIMIT_BACKEND=cache` *(default)* reuses `CacheBackend` under an isolated `shetab:rl:` prefix; switch to `memory`, `filesystem`, `redis` (`SHETAB_RATE_LIMIT_URL`), `noop`, or `SHETAB_RATE_LIMIT_ENABLED=false`.

### 4.4 CSRF Protection (`@Csrf`, `@CsrfExempt`, `CSRFConfig`)
- Configure `CSRFConfig(...)` on `Shetab(csrf=...)` to issue a double-submit cookie via `get_csrf_token()` and validate `X-CSRF-Token` or form `csrf_token` in constant time on unsafe methods (`POST`, `PUT`, `PATCH`, `DELETE`).
- Use `@CsrfExempt` for webhook/API endpoints or `@Csrf` on specific routes when app-wide CSRF is off.

### 4.5 Streaming Multipart Uploads (`UploadedFile`, `File`) & Object Storage (`SHETAB_STORAGE_*`)
- `parse_multipart_stream` reads `multipart/form-data` directly from ASGI `receive()`, enforcing `SHETAB_MAX_REQUEST_BODY_BYTES`, `max_parts`, and `max_part_header_bytes`, spooling large files to temporary disk files and guaranteeing cleanup even on validation failures or handler exceptions.
- Bind `file: UploadedFile`, `files: list[UploadedFile]`, `file: UploadedFile | None = None`, `Annotated[UploadedFile, File(max_bytes=..., allowed_types=..., alias=...)]`, and mixed `Annotated[MyForm, Form()]` or scalar `Annotated[str, Form()]` fields.
- Stream directly to storage via `await file.save(storage, prefix="uploads")` using `Inject[StorageBackend]`:
  - `SHETAB_STORAGE_BACKEND=filesystem` *(default)*: stdlib-only, atomic writes, path-traversal proof (`SHETAB_STORAGE_DIR=.shetab/uploads`).
  - `SHETAB_STORAGE_BACKEND=memory`: isolated in-memory store for tests.
  - `SHETAB_STORAGE_BACKEND=s3` (`uv add "shetabpy[s3]"`): lazy-imported `boto3` via `asyncio.to_thread` supporting AWS S3 (including IAM/IRSA), Cloudflare R2 (`SHETAB_STORAGE_ENDPOINT_URL`, `SHETAB_STORAGE_REGION=auto`), MinIO (`SHETAB_STORAGE_FORCE_PATH_STYLE=true`), and presigned `await storage.url(key, expires_in=3600)`.

---

## 5. Optional `@Transactional` (`[db]`) & Lifecycle Decorators (`@OnBoot` / `@OnShutdown`)

- **`@Transactional` (`from shetabpy.database import Transactional`):**
  - Wraps async route handlers or `@Service` async methods in `async with transaction(session):` (automatic commit on success, rollback on exception, savepoint nesting if already in a transaction).
  - Validated at build time: requires `async def` and an `Inject[AsyncSession]` parameter (on the handler, controller `__init__`, or `@Service.__init__`), raising `RouteValidationError` or `DIError` otherwise.
  - Core Python-only apps never import `sqlalchemy` unless `shetabpy.database` is explicitly imported.
- **`@OnBoot(order=0)` / `@OnShutdown(order=0)`:**
  - Auto-discovered during caller discovery, `--scan`, and `shetabpy build` and emitted deterministically into `.shetab/compiled_app.py` and `.shetab/manifest.json`.
  - Startup hooks execute ascending by `(order, module, qualname)`; user shutdown hooks execute ascending by `(order, module, qualname)` **before** DI/storage/cache teardown.

---

## 6. Intentionally Skipped & Deferred Annotations

- **Intentionally Skipped (Redundant / Anti-Pythonic):**
  - `Param`, `Body`, `Validate` (inferred directly from type annotations and Pydantic `TypeAdapter`)
  - `Expose`, `Exclude`, `Groups` (use explicit Pydantic DTOs so OpenAPI and `.shetab/types.ts` remain exact)
  - `Intercept` (covered by `@UseMiddleware`)
  - `Produces` / `Consumes` (inferred from `render=`, return types, `Form`, and `UploadedFile`)
  - `Sensitive` (use Pydantic `SecretStr` + `shetabpy.logging.redact_mapping`)
  - `Bind` (already `@Service(provides=...)` / `@Provider(provides=...)`)
- **Explicitly Deferred (Waiting for Dedicated Subsystems):**
  - `@Audit`, `@Listen`, `@Schedule`, `@Broadcast` / `@MessagePattern` (require dedicated audit sink, typed event bus, distributed-locked scheduler worker, and WebSocket/broker subsystems).
