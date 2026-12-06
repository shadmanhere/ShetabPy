"""Atomic, path-traversal-proof local filesystem StorageBackend (500MB VPS default)."""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from collections.abc import AsyncIterator
from contextlib import suppress
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from shetabpy.storage.interfaces import (
    ReadableBinaryStream,
    StorageConfig,
    StorageData,
    StoredObject,
    build_public_url,
    normalize_storage_key,
)

_CHUNK_SIZE = 65_536


class FilesystemStorageBackend:
    """STDLIB-only disk StorageBackend with atomic writes and path-traversal protection."""

    def __init__(self, config: StorageConfig | None = None) -> None:
        self._config = config if config is not None else StorageConfig(backend="filesystem")
        self._root = Path(self._config.dir).resolve()
        self._prefix = self._config.key_prefix
        self._public_base_url = self._config.public_base_url

    def _resolve_path(self, key: str) -> tuple[str, Path]:
        rel_key = normalize_storage_key(key, self._prefix)
        target = (self._root / rel_key).resolve()
        if not target.is_relative_to(self._root):
            raise ValueError(f"Storage key {key!r} escapes storage root.")
        return (rel_key, target)

    @staticmethod
    def _replace_atomic(tmp_path: Path, target: Path) -> None:
        for attempt in range(5):
            try:
                os.replace(tmp_path, target)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.005 * (attempt + 1))

    @classmethod
    def _write_bytes_atomic_sync(cls, target: Path, raw: bytes) -> tuple[int, str]:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
        digest = hashlib.md5(raw, usedforsecurity=False).hexdigest()
        try:
            with tmp_path.open("wb") as fp:
                fp.write(raw)
            cls._replace_atomic(tmp_path, target)
        finally:
            if tmp_path.exists():
                with suppress(OSError):
                    tmp_path.unlink()
        return (len(raw), digest)

    @classmethod
    def _write_stream_atomic_sync(
        cls,
        target: Path,
        stream: ReadableBinaryStream,
    ) -> tuple[int, str]:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
        hasher = hashlib.md5(usedforsecurity=False)
        size = 0
        try:
            with tmp_path.open("wb") as fp:
                while True:
                    chunk = stream.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    fp.write(chunk)
                    hasher.update(chunk)
                    size += len(chunk)
            cls._replace_atomic(tmp_path, target)
        finally:
            if tmp_path.exists():
                with suppress(OSError):
                    tmp_path.unlink()
        return (size, hasher.hexdigest())

    @staticmethod
    def _open_temp_sync(target: Path) -> tuple[Path, BinaryIO]:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
        fp = tmp_path.open("wb")
        return (tmp_path, fp)

    @classmethod
    def _finalize_temp_sync(cls, fp: BinaryIO, tmp_path: Path, target: Path) -> None:
        try:
            fp.close()
            cls._replace_atomic(tmp_path, target)
        finally:
            if tmp_path.exists():
                with suppress(OSError):
                    tmp_path.unlink()

    @staticmethod
    def _abort_temp_sync(fp: BinaryIO, tmp_path: Path) -> None:
        with suppress(OSError):
            fp.close()
        if tmp_path.exists():
            with suppress(OSError):
                tmp_path.unlink()

    @staticmethod
    def _read_bytes_sync(target: Path) -> bytes | None:
        try:
            return target.read_bytes()
        except FileNotFoundError:
            return None

    @staticmethod
    def _delete_sync(target: Path) -> bool:
        try:
            target.unlink()
            return True
        except FileNotFoundError:
            return False

    def _ping_sync(self) -> bool:
        self._root.mkdir(parents=True, exist_ok=True)
        probe = self._root / f".probe.{uuid4().hex}.tmp"
        try:
            with probe.open("wb") as fp:
                fp.write(b"ok")
            return True
        except OSError:
            return False
        finally:
            if probe.exists():
                with suppress(OSError):
                    probe.unlink()

    async def put(
        self,
        key: str,
        data: StorageData,
        *,
        content_type: str = "application/octet-stream",
    ) -> StoredObject:
        """Store *data* atomically on disk under *key*."""
        rel_key, target = self._resolve_path(key)
        if isinstance(data, (bytes, bytearray, memoryview)):
            raw = bytes(data)
            size, etag = await asyncio.to_thread(self._write_bytes_atomic_sync, target, raw)
        elif isinstance(data, ReadableBinaryStream):
            size, etag = await asyncio.to_thread(self._write_stream_atomic_sync, target, data)
        else:
            tmp_path, fp = await asyncio.to_thread(self._open_temp_sync, target)
            hasher = hashlib.md5(usedforsecurity=False)
            size = 0
            try:
                async for chunk in data:
                    if not chunk:
                        continue
                    chunk_bytes = bytes(chunk)
                    await asyncio.to_thread(fp.write, chunk_bytes)
                    hasher.update(chunk_bytes)
                    size += len(chunk_bytes)
            except BaseException:
                await asyncio.to_thread(self._abort_temp_sync, fp, tmp_path)
                raise
            await asyncio.to_thread(self._finalize_temp_sync, fp, tmp_path, target)
            etag = hasher.hexdigest()

        return StoredObject(
            key=rel_key,
            size=size,
            content_type=content_type,
            etag=etag,
            url=build_public_url(self._public_base_url, rel_key),
        )

    async def get(self, key: str) -> bytes | None:
        """Read full bytes for *key*, or None if missing."""
        _, target = self._resolve_path(key)
        return await asyncio.to_thread(self._read_bytes_sync, target)

    async def stream(self, key: str, *, chunk_size: int = _CHUNK_SIZE) -> AsyncIterator[bytes]:
        """Yield object bytes for *key* in chunks without loading the full file."""
        if chunk_size < 1:
            raise ValueError("chunk_size must be >= 1.")
        _, target = self._resolve_path(key)
        fp = await asyncio.to_thread(target.open, "rb")
        try:
            while True:
                chunk = await asyncio.to_thread(fp.read, chunk_size)
                if not chunk:
                    break
                yield chunk
        finally:
            await asyncio.to_thread(fp.close)

    async def delete(self, key: str) -> bool:
        """Delete *key* if present, returning True when removed."""
        _, target = self._resolve_path(key)
        return await asyncio.to_thread(self._delete_sync, target)

    async def exists(self, key: str) -> bool:
        """Return True if *key* exists as a file."""
        _, target = self._resolve_path(key)
        return await asyncio.to_thread(target.is_file)

    async def url(self, key: str, *, expires_in: int | None = None) -> str | None:
        """Return configured public URL for *key*, or None if no public_base_url is set."""
        del expires_in
        rel_key, _ = self._resolve_path(key)
        return build_public_url(self._public_base_url, rel_key)

    async def startup(self) -> None:
        """Ensure the root storage directory exists."""
        await asyncio.to_thread(self._root.mkdir, parents=True, exist_ok=True)

    async def shutdown(self) -> None:
        """No-op shutdown for filesystem storage."""
        return None

    async def ping(self) -> bool:
        """Verify the storage root directory is writable."""
        return await asyncio.to_thread(self._ping_sync)
