"""Atomic, bounded, 2-level sharded filesystem CacheBackend (default for 500MB VPS)."""

from __future__ import annotations

import asyncio
import hashlib
import os
import struct
import threading
import time
from contextlib import suppress
from pathlib import Path
from uuid import uuid4
from weakref import WeakValueDictionary

from shetabpy.cache.interfaces import CacheConfig

_HEADER_MAGIC = b"SHC1"
_HEADER_STRUCT = struct.Struct(">4sd")
_STALE_LOCK_SECONDS = 10.0


class FilesystemCacheBackend:
    """STDLIB-only disk cache with SHA-256 2-level sharding, atomic writes, and bounded eviction."""

    def __init__(self, config: CacheConfig | None = None) -> None:
        self._config = config if config is not None else CacheConfig(backend="filesystem")
        self._root = Path(self._config.dir).resolve()
        self._prefix = self._config.key_prefix
        self._default_ttl = self._config.default_ttl
        self._max_bytes = self._config.max_bytes
        self._max_entries = self._config.max_entries
        self._locks_guard = threading.Lock()
        self._key_locks: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()

    def _entry_path(self, key: str) -> Path:
        digest = hashlib.sha256(f"{self._prefix}{key}".encode()).hexdigest()
        return self._root / digest[:2] / digest[2:4] / f"{digest}.bin"

    def _get_key_lock(self, key_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._key_locks.get(key_id)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[key_id] = lock
            return lock

    def _resolve_ttl(self, ttl: int | None) -> int:
        resolved = self._default_ttl if ttl is None else ttl
        if resolved < 1:
            raise ValueError(f"Cache TTL must be >= 1 second, got {resolved}.")
        return resolved

    @staticmethod
    def _encode_envelope(payload: bytes, expires_at: float) -> bytes:
        return _HEADER_STRUCT.pack(_HEADER_MAGIC, expires_at) + payload

    @staticmethod
    def _decode_envelope(raw: bytes, now: float) -> tuple[bool, float, bytes]:
        if len(raw) < _HEADER_STRUCT.size:
            return (False, 0.0, b"")
        magic, expires_at = _HEADER_STRUCT.unpack_from(raw, 0)
        if magic != _HEADER_MAGIC:
            return (False, 0.0, b"")
        if expires_at > 0.0 and now >= expires_at:
            return (False, expires_at, b"")
        return (True, expires_at, raw[_HEADER_STRUCT.size :])

    @staticmethod
    def _write_atomic_sync(target: Path, data: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
        try:
            with tmp_path.open("wb") as fp:
                fp.write(data)
            for attempt in range(5):
                try:
                    os.replace(tmp_path, target)
                    return
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.005 * (attempt + 1))
        finally:
            if tmp_path.exists():
                with suppress(OSError):
                    tmp_path.unlink()

    def _read_valid_sync(self, target: Path, now: float) -> tuple[bool, float, bytes]:
        try:
            raw = target.read_bytes()
        except FileNotFoundError:
            return (False, 0.0, b"")
        except OSError:
            return (False, 0.0, b"")
        ok, expires_at, payload = self._decode_envelope(raw, now)
        if not ok:
            with suppress(OSError):
                target.unlink()
            return (False, 0.0, b"")
        return (True, expires_at, payload)

    def _evict_if_needed_sync(self) -> None:
        if not self._root.exists():
            return
        now = time.time()
        live_entries: list[tuple[int, int, Path]] = []
        total_bytes = 0

        for bin_path in self._root.rglob("*.bin"):
            try:
                st = bin_path.stat()
            except OSError:
                continue
            try:
                with bin_path.open("rb") as fp:
                    header = fp.read(_HEADER_STRUCT.size)
            except OSError:
                continue
            if len(header) < _HEADER_STRUCT.size:
                with suppress(OSError):
                    bin_path.unlink()
                continue
            magic, expires_at = _HEADER_STRUCT.unpack(header)
            if magic != _HEADER_MAGIC or (expires_at > 0.0 and now >= expires_at):
                with suppress(OSError):
                    bin_path.unlink()
                continue
            payload_size = max(0, st.st_size - _HEADER_STRUCT.size)
            total_bytes += payload_size
            live_entries.append((st.st_mtime_ns, payload_size, bin_path))

        if total_bytes <= self._max_bytes and len(live_entries) <= self._max_entries:
            return

        live_entries.sort(key=lambda item: item[0])
        count = len(live_entries)
        for _, payload_size, path in live_entries:
            if total_bytes <= self._max_bytes and count <= self._max_entries:
                break
            with suppress(OSError):
                path.unlink()
            total_bytes -= payload_size
            count -= 1

    def _get_sync(self, key: str) -> bytes | None:
        target = self._entry_path(key)
        ok, _, payload = self._read_valid_sync(target, time.time())
        return payload if ok else None

    def _set_sync(self, key: str, value: bytes, ttl: int) -> None:
        if len(value) > self._max_bytes:
            return
        target = self._entry_path(key)
        envelope = self._encode_envelope(value, time.time() + ttl)
        self._write_atomic_sync(target, envelope)
        self._evict_if_needed_sync()

    def _delete_sync(self, key: str) -> bool:
        target = self._entry_path(key)
        try:
            target.unlink()
            return True
        except FileNotFoundError:
            return False

    def _incr_sync(self, key: str, amount: int, ttl: int) -> int:
        target = self._entry_path(key)
        lock_file = target.with_suffix(".lock")
        key_lock = self._get_key_lock(target.stem)

        with key_lock:
            target.parent.mkdir(parents=True, exist_ok=True)
            deadline = time.monotonic() + _STALE_LOCK_SECONDS
            fd: int | None = None
            while fd is None:
                try:
                    fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                except FileExistsError as exc:
                    try:
                        if time.time() - lock_file.stat().st_mtime > _STALE_LOCK_SECONDS:
                            lock_file.unlink()
                            continue
                    except OSError:
                        pass
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out waiting for cache lock on {target.name}."
                        ) from exc
                    time.sleep(0.002)

            try:
                now = time.time()
                ok, old_exp, old_bytes = self._read_valid_sync(target, now)
                current = 0
                expires_at = now + ttl
                if ok:
                    try:
                        current = int(old_bytes.decode("ascii"))
                    except (UnicodeDecodeError, ValueError):
                        current = 0
                    expires_at = old_exp
                new_val = current + amount
                envelope = self._encode_envelope(str(new_val).encode("ascii"), expires_at)
                self._write_atomic_sync(target, envelope)
                return new_val
            finally:
                with suppress(OSError):
                    os.close(fd)
                with suppress(OSError):
                    lock_file.unlink()

    def _clear_sync(self) -> None:
        if not self._root.exists():
            return
        for path in self._root.rglob("*.bin"):
            with suppress(OSError):
                path.unlink()

    def _ping_sync(self) -> bool:
        self._root.mkdir(parents=True, exist_ok=True)
        probe = self._root / f".probe.{uuid4().hex}.tmp"
        try:
            probe.write_bytes(b"ok")
            return True
        except OSError:
            return False
        finally:
            if probe.exists():
                with suppress(OSError):
                    probe.unlink()

    async def get(self, key: str) -> bytes | None:
        return await asyncio.to_thread(self._get_sync, key)

    async def set(self, key: str, value: bytes, *, ttl: int | None = None) -> None:
        resolved_ttl = self._resolve_ttl(ttl)
        await asyncio.to_thread(self._set_sync, key, value, resolved_ttl)

    async def delete(self, key: str) -> bool:
        return await asyncio.to_thread(self._delete_sync, key)

    async def incr(self, key: str, amount: int = 1, *, ttl: int | None = None) -> int:
        resolved_ttl = self._resolve_ttl(ttl)
        return await asyncio.to_thread(self._incr_sync, key, amount, resolved_ttl)

    async def clear(self) -> None:
        await asyncio.to_thread(self._clear_sync)

    async def startup(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    async def ping(self) -> bool:
        return await asyncio.to_thread(self._ping_sync)
