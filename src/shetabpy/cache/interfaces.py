"""Cache configuration, CacheBackend protocol, and NoopCacheBackend."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class CacheConfig(BaseSettings):
    """Immutable cache configuration loaded from SHETAB_CACHE_* environment variables."""

    model_config = SettingsConfigDict(
        env_prefix="SHETAB_CACHE_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    backend: str = "filesystem"
    dir: str = ".shetab/cache"
    url: str | None = None
    key_prefix: str = "shetab:"
    default_ttl: int = Field(default=300, ge=1)
    max_bytes: int = Field(default=104_857_600, ge=1)
    max_entries: int = Field(default=10_000, ge=1)
    socket_timeout: float = Field(default=2.0, gt=0)
    fail_open: bool = True

    @field_validator("url", mode="before")
    @classmethod
    def _normalize_empty_url(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value


@runtime_checkable
class CacheBackend(Protocol):
    """Async pluggable cache backend protocol shared across @Cache, DI, and rate limiting."""

    async def get(self, key: str) -> bytes | None:
        """Fetch raw cached bytes for *key*, or None if missing or expired."""
        ...

    async def set(self, key: str, value: bytes, *, ttl: int | None = None) -> None:
        """Store raw *value* bytes under *key* with optional TTL in seconds."""
        ...

    async def delete(self, key: str) -> bool:
        """Delete *key* if present, returning True if an entry was removed."""
        ...

    async def incr(self, key: str, amount: int = 1, *, ttl: int | None = None) -> int:
        """Atomically increment an integer counter under *key* and return the new value."""
        ...

    async def clear(self) -> None:
        """Clear all entries managed by this cache backend."""
        ...

    async def startup(self) -> None:
        """Initialize backend resources on application startup."""
        ...

    async def shutdown(self) -> None:
        """Release backend resources cleanly on application shutdown."""
        ...

    async def ping(self) -> bool:
        """Verify backend health/reachability."""
        ...


class NoopCacheBackend:
    """No-operation cache backend useful for disabling caching via environment config."""

    def __init__(self, config: CacheConfig | None = None) -> None:
        self._config = config if config is not None else CacheConfig(backend="noop")

    async def get(self, key: str) -> bytes | None:
        del key
        return None

    async def set(self, key: str, value: bytes, *, ttl: int | None = None) -> None:
        del key, value, ttl

    async def delete(self, key: str) -> bool:
        del key
        return False

    async def incr(self, key: str, amount: int = 1, *, ttl: int | None = None) -> int:
        del key, ttl
        return amount

    async def clear(self) -> None:
        return None

    async def startup(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    async def ping(self) -> bool:
        return True
