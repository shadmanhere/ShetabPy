"""Env-switchable rate limiting backends, @RateLimit decorator, and ASGI wrapper."""

from __future__ import annotations

import importlib
import inspect
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol, cast, runtime_checkable

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from shetabpy.core.asgi import ASGIHeader, HTTPScope, Receive, Send
from shetabpy.core.context import set_active_render_mode
from shetabpy.core.metadata import (
    RATE_LIMIT_META_ATTR,
    RateLimitMetadata,
    RenderMode,
    get_rate_limit_metadata,
)
from shetabpy.exceptions import ConfigurationError, HTTPException, RouteValidationError
from shetabpy.http.request import Request
from shetabpy.http.security import get_auth_identity

if TYPE_CHECKING:
    from shetabpy.cache import CacheBackend

_RL_LOGGER = logging.getLogger("shetabpy.ratelimit")

RateLimitKey = Literal["ip", "user"] | Callable[..., str]


class RateLimitConfig(BaseSettings):
    """Immutable rate-limit configuration loaded from SHETAB_RATE_LIMIT_* env vars."""

    model_config = SettingsConfigDict(
        env_prefix="SHETAB_RATE_LIMIT_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    backend: str = "cache"
    enabled: bool = True
    key_prefix: str = "shetab:rl:"
    dir: str = ".shetab/ratelimit"
    url: str | None = None
    max_entries: int = Field(default=50_000, ge=1)
    fail_open: bool = True

    @field_validator("url", mode="before")
    @classmethod
    def _normalize_empty_url(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    """Result of evaluating a single rate-limit bucket check."""

    allowed: bool
    limit: int
    remaining: int
    reset_after: int
    reset_at: int


@runtime_checkable
class RateLimitBackend(Protocol):
    """Async pluggable backend for rate-limit counter evaluation."""

    async def check_and_increment(
        self,
        key: str,
        limit: int,
        window_seconds: int,
    ) -> RateLimitDecision:
        """Increment *key* within its current window and return a RateLimitDecision."""
        ...

    async def startup(self) -> None:
        """Initialize backend resources on application startup."""
        ...

    async def shutdown(self) -> None:
        """Release backend resources on application shutdown."""
        ...

    async def ping(self) -> bool:
        """Verify backend health/reachability."""
        ...


class CacheRateLimitBackend:
    """Fixed-window RateLimitBackend backed by a CacheBackend instance."""

    def __init__(
        self,
        cache_backend: CacheBackend,
        *,
        key_prefix: str = "shetab:rl:",
        owns_cache: bool = False,
    ) -> None:
        self._cache = cache_backend
        self._key_prefix = key_prefix
        self._owns_cache = owns_cache

    async def check_and_increment(
        self,
        key: str,
        limit: int,
        window_seconds: int,
    ) -> RateLimitDecision:
        now = time.time()
        bucket = int(now // window_seconds)
        reset_at = (bucket + 1) * window_seconds
        reset_after = max(1, int(reset_at - now))
        bucket_key = f"{self._key_prefix}{key}:{window_seconds}:{bucket}"
        count = await self._cache.incr(bucket_key, 1, ttl=window_seconds + 1)
        remaining = max(0, limit - count)
        return RateLimitDecision(
            allowed=count <= limit,
            limit=limit,
            remaining=remaining,
            reset_after=reset_after,
            reset_at=reset_at,
        )

    async def startup(self) -> None:
        if self._owns_cache:
            await self._cache.startup()

    async def shutdown(self) -> None:
        if self._owns_cache:
            await self._cache.shutdown()

    async def ping(self) -> bool:
        return await self._cache.ping()


class NoopRateLimitBackend:
    """No-operation RateLimitBackend used when disabled or backend='noop'."""

    def __init__(self, config: RateLimitConfig | None = None) -> None:
        self._config = config if config is not None else RateLimitConfig(backend="noop")

    async def check_and_increment(
        self,
        key: str,
        limit: int,
        window_seconds: int,
    ) -> RateLimitDecision:
        del key
        now = int(time.time())
        return RateLimitDecision(
            allowed=True,
            limit=limit,
            remaining=limit,
            reset_after=window_seconds,
            reset_at=now + window_seconds,
        )

    async def startup(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    async def ping(self) -> bool:
        return True


def _load_custom_rate_limit_backend(
    spec: str,
    config: RateLimitConfig,
    cache_backend: CacheBackend | None,
) -> RateLimitBackend:
    module_name, _, attr_path = spec.partition(":")
    if not module_name.strip() or not attr_path.strip():
        raise ConfigurationError(
            f"Invalid custom rate-limit backend specification {spec!r}. "
            "Expected 'module.path:factory'."
        )
    try:
        module = importlib.import_module(module_name.strip())
    except ImportError as exc:
        raise ConfigurationError(
            f"Failed to import custom rate-limit backend module {module_name!r}: {exc}"
        ) from exc

    target: object = module
    for part in attr_path.strip().split("."):
        target = getattr(target, part, None)
        if target is None:
            raise ConfigurationError(
                f"Custom rate-limit backend {spec!r} could not resolve attribute {part!r}."
            )

    if isinstance(target, RateLimitBackend) and not callable(target):
        return target
    if not callable(target):
        raise ConfigurationError(
            f"Custom rate-limit backend {spec!r} must be callable or a RateLimitBackend instance."
        )

    try:
        sig = inspect.signature(target)
        pos_params = [
            p
            for p in sig.parameters.values()
            if p.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.VAR_POSITIONAL,
            )
        ]
        factory_fn = cast("Callable[..., object]", target)
        if len(pos_params) >= 2:
            instance: object = factory_fn(config, cache_backend)
        elif len(pos_params) == 1:
            instance = factory_fn(config)
        else:
            instance = factory_fn()
    except Exception as exc:
        raise ConfigurationError(
            f"Custom rate-limit backend factory {spec!r} failed: {exc}"
        ) from exc

    if not isinstance(instance, RateLimitBackend):
        raise ConfigurationError(
            f"Custom rate-limit backend {spec!r} returned {instance!r}, "
            "which does not implement the RateLimitBackend protocol."
        )
    return instance


def create_rate_limit_backend(
    config: RateLimitConfig | None = None,
    *,
    cache_backend: CacheBackend | None = None,
) -> RateLimitBackend:
    """Instantiate a RateLimitBackend from *config* (or SHETAB_RATE_LIMIT_* env vars)."""
    from shetabpy.cache import (
        CacheConfig,
        FilesystemCacheBackend,
        InMemoryCacheBackend,
        RedisCacheBackend,
        create_cache_backend,
    )

    resolved = config if config is not None else RateLimitConfig()
    if not resolved.enabled:
        return NoopRateLimitBackend(resolved)

    raw_backend = resolved.backend.strip()
    if ":" in raw_backend:
        return _load_custom_rate_limit_backend(raw_backend, resolved, cache_backend)

    normalized = raw_backend.lower()
    if normalized == "cache":
        if cache_backend is not None:
            return CacheRateLimitBackend(
                cache_backend,
                key_prefix=resolved.key_prefix,
                owns_cache=False,
            )
        return CacheRateLimitBackend(
            create_cache_backend(),
            key_prefix=resolved.key_prefix,
            owns_cache=True,
        )

    if normalized == "memory":
        mem_cache = InMemoryCacheBackend(
            CacheConfig(backend="memory", max_entries=resolved.max_entries, key_prefix="")
        )
        return CacheRateLimitBackend(
            mem_cache,
            key_prefix=resolved.key_prefix,
            owns_cache=True,
        )

    if normalized == "filesystem":
        fs_cache = FilesystemCacheBackend(
            CacheConfig(
                backend="filesystem",
                dir=resolved.dir,
                max_entries=resolved.max_entries,
                key_prefix="",
            )
        )
        return CacheRateLimitBackend(
            fs_cache,
            key_prefix=resolved.key_prefix,
            owns_cache=True,
        )

    if normalized == "redis":
        if not resolved.url:
            raise ConfigurationError(
                "SHETAB_RATE_LIMIT_URL must be set when using SHETAB_RATE_LIMIT_BACKEND='redis'."
            )
        redis_cache = RedisCacheBackend(
            CacheConfig(backend="redis", url=resolved.url, key_prefix="")
        )
        return CacheRateLimitBackend(
            redis_cache,
            key_prefix=resolved.key_prefix,
            owns_cache=True,
        )

    if normalized == "noop":
        return NoopRateLimitBackend(resolved)

    raise ConfigurationError(
        f"Unknown rate-limit backend {resolved.backend!r}. Expected 'cache', 'memory', "
        "'filesystem', 'redis', 'noop', or 'module.path:factory'."
    )


class RateLimitDecorator(Protocol):
    """Protocol preserving the decorated route handler or controller's static type."""

    def __call__[TTarget: Callable[..., object]](self, target: TTarget) -> TTarget: ...


def RateLimit(
    requests: int,
    window_seconds: int,
    *,
    key: RateLimitKey = "ip",
    scope_name: str | None = None,
) -> RateLimitDecorator:
    """Attach compile-time validated RateLimitMetadata to a route handler or controller."""
    raw_req = cast("object", requests)
    if isinstance(raw_req, bool) or not isinstance(raw_req, int) or raw_req < 1:
        raise RouteValidationError(
            f"@RateLimit requests must be a positive integer, got {requests!r}."
        )
    raw_win = cast("object", window_seconds)
    if isinstance(raw_win, bool) or not isinstance(raw_win, int) or raw_win < 1:
        raise RouteValidationError(
            f"@RateLimit window_seconds must be a positive integer, got {window_seconds!r}."
        )

    raw_key = cast("object", key)
    if isinstance(raw_key, str):
        if raw_key not in {"ip", "user"}:
            raise RouteValidationError(
                f"Invalid @RateLimit key {key!r}. Expected 'ip', 'user', or a callable."
            )
        normalized_key: Literal["ip", "user"] | Callable[..., str] = cast(
            "Literal['ip', 'user']",
            raw_key,
        )
    elif callable(raw_key):
        normalized_key = key
    else:
        raise RouteValidationError(
            f"Invalid @RateLimit key {key!r}. Expected 'ip', 'user', or a callable."
        )

    if scope_name is not None:
        raw_scope = cast("object", scope_name)
        if not isinstance(raw_scope, str) or not raw_scope.strip():
            raise RouteValidationError("@RateLimit scope_name must be a non-empty string.")
        normalized_scope: str | None = raw_scope.strip()
    else:
        normalized_scope = None

    meta = RateLimitMetadata(
        requests=raw_req,
        window_seconds=raw_win,
        key=normalized_key,
        scope_name=normalized_scope,
    )

    def decorator[TTarget: Callable[..., object]](target: TTarget) -> TTarget:
        existing = get_rate_limit_metadata(target)
        setattr(target, RATE_LIMIT_META_ATTR, (meta, *existing))
        return target

    return decorator


def _callable_accepts_arg(fn: Callable[..., object]) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return any(
        p.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.VAR_POSITIONAL,
        )
        for p in sig.parameters.values()
    )


_RouteDispatch = Callable[[HTTPScope, Receive, Send, dict[str, str]], Awaitable[None]]


def _build_rate_limit_headers(decision: RateLimitDecision) -> list[ASGIHeader]:
    return [
        (b"x-ratelimit-limit", str(decision.limit).encode("ascii")),
        (b"x-ratelimit-remaining", str(decision.remaining).encode("ascii")),
        (b"x-ratelimit-reset", str(decision.reset_at).encode("ascii")),
    ]


def wrap_route_handler_with_rate_limit(
    route_handler: _RouteDispatch,
    rules: Sequence[RateLimitMetadata],
    backend: RateLimitBackend,
    config: RateLimitConfig,
    *,
    default_scope: str,
    render_mode: RenderMode | None = None,
    set_render_mode: bool = False,
) -> _RouteDispatch:
    """Wrap a compiled route dispatch callable with rate-limit enforcement and headers."""
    if not rules or not config.enabled:
        return route_handler

    compiled_rules = tuple(
        (
            rule,
            callable(rule.key) and _callable_accepts_arg(rule.key),
        )
        for rule in rules
    )

    async def _rate_limited_dispatch(
        scope: HTTPScope,
        receive: Receive,
        send: Send,
        path_params: dict[str, str],
    ) -> None:
        if set_render_mode:
            set_active_render_mode(render_mode)

        req = Request(scope, receive, path_params=path_params)
        tightest: RateLimitDecision | None = None

        for rule, key_accepts_req in compiled_rules:
            if callable(rule.key):
                raw_custom = rule.key(req) if key_accepts_req else rule.key()
                key_part = str(raw_custom)
            elif rule.key == "user":
                identity = get_auth_identity()
                if identity is not None:
                    key_part = f"user:{identity.subject}"
                else:
                    key_part = f"ip:{req.client_ip or 'unknown'}"
            else:
                key_part = f"ip:{req.client_ip or 'unknown'}"

            scope_label = rule.scope_name or default_scope
            bucket_key = f"{scope_label}:{key_part}"
            try:
                decision = await backend.check_and_increment(
                    bucket_key,
                    rule.requests,
                    rule.window_seconds,
                )
            except Exception as exc:
                if not config.fail_open:
                    raise
                _RL_LOGGER.warning(
                    "Rate limit backend failed for key %r (fail_open=True): %s",
                    bucket_key,
                    exc,
                )
                now_sec = int(time.time())
                decision = RateLimitDecision(
                    allowed=True,
                    limit=rule.requests,
                    remaining=rule.requests,
                    reset_after=rule.window_seconds,
                    reset_at=now_sec + rule.window_seconds,
                )

            if not decision.allowed:
                raise HTTPException(
                    429,
                    "Too Many Requests",
                    error_code="rate_limit_exceeded",
                    headers={
                        "Retry-After": str(decision.reset_after),
                        "X-RateLimit-Limit": str(decision.limit),
                        "X-RateLimit-Remaining": "0",
                        "X-RateLimit-Reset": str(decision.reset_at),
                    },
                )

            if tightest is None or decision.remaining < tightest.remaining:
                tightest = decision

        if tightest is None:
            await route_handler(scope, receive, send, path_params)
            return

        extra_headers = _build_rate_limit_headers(tightest)

        async def _send_with_rl_headers(message: dict[str, object]) -> None:
            if message.get("type") == "http.response.start":
                raw_headers = message.get("headers")
                existing: list[ASGIHeader] = (
                    list(cast("Iterable[ASGIHeader]", raw_headers))
                    if raw_headers is not None
                    else []
                )
                present = {k.lower() for k, _ in existing}
                missing = [(k, v) for k, v in extra_headers if k not in present]
                if missing:
                    updated = dict(message)
                    updated["headers"] = [*existing, *missing]
                    await send(updated)
                    return
            await send(message)

        await route_handler(scope, receive, _send_with_rl_headers, path_params)

    return _rate_limited_dispatch
