"""Bounded LRU in-memory CacheBackend implementation."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict

from shetabpy.cache.interfaces import CacheConfig


class InMemoryCacheBackend:
    """Thread/task-safe bounded LRU + TTL in-process cache backend."""

    def __init__(self, config: CacheConfig | None = None) -> None:
        self._config = config if config is not None else CacheConfig(backend="memory")
        self._prefix = self._config.key_prefix
        self._default_ttl = self._config.default_ttl
        self._max_bytes = self._config.max_bytes
        self._max_entries = self._config.max_entries
        self._store: OrderedDict[str, tuple[float | None, bytes]] = OrderedDict()
        self._total_bytes: int = 0
        self._lock: asyncio.Lock = asyncio.Lock()

    def _full_key(self, key: str) -> str:
        return f"{self._prefix}{key}"

    def _resolve_ttl(self, ttl: int | None) -> int:
        resolved = self._default_ttl if ttl is None else ttl
        if resolved < 1:
            raise ValueError(f"Cache TTL must be >= 1 second, got {resolved}.")
        return resolved

    def _purge_expired_locked(self, now: float) -> None:
        expired_keys = [
            k
            for k, (expires_at, _) in self._store.items()
            if expires_at is not None and now >= expires_at
        ]
        for k in expired_keys:
            _, data = self._store.pop(k)
            self._total_bytes -= len(data)

    def _evict_for_space_locked(self, incoming_size: int) -> None:
        while self._store and (
            len(self._store) >= self._max_entries
            or self._total_bytes + incoming_size > self._max_bytes
        ):
            _, (_, evicted) = self._store.popitem(last=False)
            self._total_bytes -= len(evicted)

    async def get(self, key: str) -> bytes | None:
        full_key = self._full_key(key)
        now = time.monotonic()
        async with self._lock:
            entry = self._store.get(full_key)
            if entry is None:
                return None
            expires_at, data = entry
            if expires_at is not None and now >= expires_at:
                self._store.pop(full_key, None)
                self._total_bytes -= len(data)
                return None
            self._store.move_to_end(full_key)
            return data

    async def set(self, key: str, value: bytes, *, ttl: int | None = None) -> None:
        resolved_ttl = self._resolve_ttl(ttl)
        size = len(value)
        if size > self._max_bytes:
            return
        full_key = self._full_key(key)
        expires_at = time.monotonic() + resolved_ttl
        async with self._lock:
            existing = self._store.pop(full_key, None)
            if existing is not None:
                self._total_bytes -= len(existing[1])
            self._purge_expired_locked(time.monotonic())
            self._evict_for_space_locked(size)
            self._store[full_key] = (expires_at, value)
            self._total_bytes += size

    async def delete(self, key: str) -> bool:
        full_key = self._full_key(key)
        async with self._lock:
            existing = self._store.pop(full_key, None)
            if existing is None:
                return False
            self._total_bytes -= len(existing[1])
            return True

    async def incr(self, key: str, amount: int = 1, *, ttl: int | None = None) -> int:
        resolved_ttl = self._resolve_ttl(ttl)
        full_key = self._full_key(key)
        now = time.monotonic()
        async with self._lock:
            existing = self._store.get(full_key)
            expires_at: float | None = now + resolved_ttl
            current_val = 0
            if existing is not None:
                old_exp, old_bytes = existing
                if old_exp is None or now < old_exp:
                    try:
                        current_val = int(old_bytes.decode("ascii"))
                    except (UnicodeDecodeError, ValueError):
                        current_val = 0
                    expires_at = old_exp
                else:
                    self._store.pop(full_key, None)
                    self._total_bytes -= len(old_bytes)

            new_val = current_val + amount
            encoded = str(new_val).encode("ascii")
            old_entry = self._store.pop(full_key, None)
            if old_entry is not None:
                self._total_bytes -= len(old_entry[1])
            self._evict_for_space_locked(len(encoded))
            self._store[full_key] = (expires_at, encoded)
            self._total_bytes += len(encoded)
            return new_val

    async def clear(self) -> None:
        async with self._lock:
            self._store.clear()
            self._total_bytes = 0

    async def startup(self) -> None:
        return None

    async def shutdown(self) -> None:
        async with self._lock:
            self._store.clear()
            self._total_bytes = 0

    async def ping(self) -> bool:
        return True
