"""In-memory StorageBackend for fast, isolated unit and integration tests."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator

from shetabpy.storage.interfaces import (
    ReadableBinaryStream,
    StorageConfig,
    StorageData,
    StoredObject,
    build_public_url,
    normalize_storage_key,
)


class InMemoryStorageBackend:
    """Instance-isolated in-memory object store implementing StorageBackend."""

    def __init__(self, config: StorageConfig | None = None) -> None:
        self._config = config if config is not None else StorageConfig(backend="memory")
        self._prefix = self._config.key_prefix
        self._public_base_url = self._config.public_base_url
        self._objects: dict[str, tuple[bytes, str, str]] = {}

    async def put(
        self,
        key: str,
        data: StorageData,
        *,
        content_type: str = "application/octet-stream",
    ) -> StoredObject:
        """Store *data* in memory under *key*."""
        rel_key = normalize_storage_key(key, self._prefix)
        if isinstance(data, (bytes, bytearray, memoryview)):
            payload = bytes(data)
        elif isinstance(data, ReadableBinaryStream):
            chunks: list[bytes] = []
            while True:
                chunk = data.read(65_536)
                if not chunk:
                    break
                chunks.append(chunk)
            payload = b"".join(chunks)
        else:
            chunks = []
            async for chunk in data:
                if chunk:
                    chunks.append(bytes(chunk))
            payload = b"".join(chunks)

        etag = hashlib.md5(payload, usedforsecurity=False).hexdigest()
        self._objects[rel_key] = (payload, content_type, etag)
        return StoredObject(
            key=rel_key,
            size=len(payload),
            content_type=content_type,
            etag=etag,
            url=build_public_url(self._public_base_url, rel_key),
        )

    async def get(self, key: str) -> bytes | None:
        """Return stored bytes for *key*, or None if missing."""
        rel_key = normalize_storage_key(key, self._prefix)
        entry = self._objects.get(rel_key)
        return entry[0] if entry is not None else None

    async def stream(self, key: str, *, chunk_size: int = 65_536) -> AsyncIterator[bytes]:
        """Yield stored bytes for *key* in chunks, raising FileNotFoundError if missing."""
        if chunk_size < 1:
            raise ValueError("chunk_size must be >= 1.")
        rel_key = normalize_storage_key(key, self._prefix)
        entry = self._objects.get(rel_key)
        if entry is None:
            raise FileNotFoundError(f"Storage object {key!r} not found.")
        payload = entry[0]
        for offset in range(0, len(payload), chunk_size):
            yield payload[offset : offset + chunk_size]

    async def delete(self, key: str) -> bool:
        """Delete *key* if present, returning True when removed."""
        rel_key = normalize_storage_key(key, self._prefix)
        return self._objects.pop(rel_key, None) is not None

    async def exists(self, key: str) -> bool:
        """Return True if *key* is stored."""
        rel_key = normalize_storage_key(key, self._prefix)
        return rel_key in self._objects

    async def url(self, key: str, *, expires_in: int | None = None) -> str | None:
        """Return configured public URL for *key*, or None."""
        del expires_in
        rel_key = normalize_storage_key(key, self._prefix)
        return build_public_url(self._public_base_url, rel_key)

    async def clear(self) -> None:
        """Remove all objects from this in-memory store."""
        self._objects.clear()

    async def startup(self) -> None:
        """No-op startup for in-memory storage."""
        return None

    async def shutdown(self) -> None:
        """No-op shutdown for in-memory storage."""
        return None

    async def ping(self) -> bool:
        """Return True."""
        return True
