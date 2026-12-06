"""Optional redis.asyncio CacheBackend (shetabpy[redis] extra for Kubernetes scaling)."""

from __future__ import annotations

import importlib
from collections.abc import Awaitable, Callable
from typing import Protocol, cast

from shetabpy.cache.interfaces import CacheConfig
from shetabpy.exceptions import ConfigurationError

_INCR_LUA = """
local val = redis.call('INCRBY', KEYS[1], tonumber(ARGV[1]))
if redis.call('TTL', KEYS[1]) < 0 then
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
end
return val
"""


class _AsyncRedisClient(Protocol):
    async def get(self, name: str) -> bytes | str | None: ...

    async def set(self, name: str, value: bytes, ex: int | None = None) -> object: ...

    async def delete(self, *names: str) -> int: ...

    async def eval(self, script: str, numkeys: int, *keys_and_args: object) -> object: ...

    async def scan(
        self,
        cursor: int = 0,
        match: str | None = None,
        count: int | None = None,
    ) -> tuple[int, list[bytes | str]]: ...

    async def ping(self) -> object: ...


class RedisCacheBackend:
    """Lazy-imported Redis CacheBackend for multi-pod Kubernetes deployments."""

    def __init__(
        self,
        config: CacheConfig | None = None,
        *,
        client: object | None = None,
    ) -> None:
        self._config = config if config is not None else CacheConfig(backend="redis")
        self._prefix = self._config.key_prefix
        self._default_ttl = self._config.default_ttl
        self._client: _AsyncRedisClient | None = cast("_AsyncRedisClient | None", client)

    def _full_key(self, key: str) -> str:
        return f"{self._prefix}{key}"

    def _resolve_ttl(self, ttl: int | None) -> int:
        resolved = self._default_ttl if ttl is None else ttl
        if resolved < 1:
            raise ValueError(f"Cache TTL must be >= 1 second, got {resolved}.")
        return resolved

    def _ensure_client(self) -> _AsyncRedisClient:
        if self._client is not None:
            return self._client
        if not self._config.url:
            raise ConfigurationError(
                "SHETAB_CACHE_URL must be set when using SHETAB_CACHE_BACKEND='redis'."
            )
        try:
            redis_asyncio = importlib.import_module("redis.asyncio")
        except ImportError as exc:
            raise ConfigurationError(
                "Redis cache backend requires the optional `shetabpy[redis]` extra "
                "(`redis>=5.2,<7`). Install it to use SHETAB_CACHE_BACKEND='redis'."
            ) from exc

        from_url = cast("Callable[..., _AsyncRedisClient]", redis_asyncio.from_url)
        self._client = from_url(
            self._config.url,
            socket_timeout=self._config.socket_timeout,
            socket_connect_timeout=self._config.socket_timeout,
            decode_responses=False,
        )
        return self._client

    async def get(self, key: str) -> bytes | None:
        client = self._ensure_client()
        raw = await client.get(self._full_key(key))
        if raw is None:
            return None
        if isinstance(raw, bytes):
            return raw
        return raw.encode("utf-8")

    async def set(self, key: str, value: bytes, *, ttl: int | None = None) -> None:
        resolved_ttl = self._resolve_ttl(ttl)
        client = self._ensure_client()
        await client.set(self._full_key(key), value, ex=resolved_ttl)

    async def delete(self, key: str) -> bool:
        client = self._ensure_client()
        removed = await client.delete(self._full_key(key))
        return int(removed) > 0

    async def incr(self, key: str, amount: int = 1, *, ttl: int | None = None) -> int:
        resolved_ttl = self._resolve_ttl(ttl)
        client = self._ensure_client()
        result = await client.eval(_INCR_LUA, 1, self._full_key(key), amount, resolved_ttl)
        return int(cast("int | str | bytes", result))

    async def clear(self) -> None:
        client = self._ensure_client()
        pattern = f"{self._prefix}*"
        cursor = 0
        while True:
            next_cursor, keys = await client.scan(cursor=cursor, match=pattern, count=200)
            if keys:
                str_keys = [k.decode("utf-8") if isinstance(k, bytes) else k for k in keys]
                await client.delete(*str_keys)
            cursor = int(next_cursor)
            if cursor == 0:
                break

    async def startup(self) -> None:
        self._ensure_client()

    async def shutdown(self) -> None:
        if self._client is None:
            return
        aclose = getattr(self._client, "aclose", None)
        if callable(aclose):
            await cast("Callable[[], Awaitable[None]]", aclose)()
        else:
            close = getattr(self._client, "close", None)
            if callable(close):
                maybe_coro = close()
                if maybe_coro is not None:
                    await cast("Awaitable[None]", maybe_coro)
        self._client = None

    async def ping(self) -> bool:
        client = self._ensure_client()
        return bool(await client.ping())
