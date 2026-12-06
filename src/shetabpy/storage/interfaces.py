"""Storage configuration, StoredObject, StorageBackend protocol, and key helpers."""

from __future__ import annotations

from collections.abc import AsyncIterable, AsyncIterator
from dataclasses import dataclass
from typing import Protocol, runtime_checkable
from urllib.parse import quote

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


@runtime_checkable
class ReadableBinaryStream(Protocol):
    """Synchronous binary stream supporting chunked reads (e.g. SpooledTemporaryFile)."""

    def read(self, size: int = -1, /) -> bytes:
        """Read up to *size* bytes from the stream, or all remaining bytes if *size* < 0."""
        ...


type StorageData = bytes | bytearray | memoryview | ReadableBinaryStream | AsyncIterable[bytes]


def _validate_key_segments(raw: str, *, label: str) -> list[str]:
    if not raw or not raw.strip():
        raise ValueError(f"Storage {label} must not be empty.")
    if "\x00" in raw or "\r" in raw or "\n" in raw:
        raise ValueError(f"Storage {label} contains invalid control characters.")
    if "\\" in raw or raw.startswith("/"):
        raise ValueError(f"Storage {label} must be a relative POSIX key without backslashes.")
    parts = raw.split("/")
    if ":" in parts[0]:
        raise ValueError(f"Storage {label} must not contain a drive prefix.")
    for segment in parts:
        if segment in {"", ".", ".."}:
            raise ValueError(f"Storage {label} contains an invalid path segment {segment!r}.")
    return parts


def normalize_storage_key(key: str, prefix: str = "") -> str:
    """Validate and normalize a relative object storage key with optional prefix."""
    key_parts = _validate_key_segments(key, label="key")
    clean_key = "/".join(key_parts)
    if prefix:
        stripped_prefix = prefix.strip("/")
        if stripped_prefix:
            prefix_parts = _validate_key_segments(stripped_prefix, label="key_prefix")
            return f"{'/'.join(prefix_parts)}/{clean_key}"
    return clean_key


def build_public_url(base_url: str | None, key: str) -> str | None:
    """Construct a public object URL from *base_url* and normalized *key*, or None."""
    if base_url is None:
        return None
    return f"{base_url.rstrip('/')}/{quote(key, safe='/')}"


class StorageConfig(BaseSettings):
    """Immutable object storage settings loaded from SHETAB_STORAGE_* env variables."""

    model_config = SettingsConfigDict(
        env_prefix="SHETAB_STORAGE_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    backend: str = "filesystem"
    dir: str = ".shetab/uploads"
    bucket: str | None = None
    endpoint_url: str | None = None
    region: str = "auto"
    access_key_id: str | None = None
    secret_access_key: SecretStr | None = None
    key_prefix: str = ""
    public_base_url: str | None = None
    force_path_style: bool = False

    @field_validator(
        "bucket",
        "endpoint_url",
        "access_key_id",
        "secret_access_key",
        "public_base_url",
        mode="before",
    )
    @classmethod
    def _normalize_empty_optional_str(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value


@dataclass(frozen=True, slots=True)
class StoredObject:
    """Metadata describing an object written to a StorageBackend."""

    key: str
    size: int
    content_type: str = "application/octet-stream"
    etag: str | None = None
    url: str | None = None


@runtime_checkable
class StorageBackend(Protocol):
    """Async pluggable object storage backend protocol (filesystem -> S3/R2/custom)."""

    async def put(
        self,
        key: str,
        data: StorageData,
        *,
        content_type: str = "application/octet-stream",
    ) -> StoredObject:
        """Store *data* under *key* and return StoredObject metadata."""
        ...

    async def get(self, key: str) -> bytes | None:
        """Fetch full object bytes for *key*, or None if missing."""
        ...

    def stream(self, key: str, *, chunk_size: int = 65_536) -> AsyncIterator[bytes]:
        """Stream object bytes for *key* in chunks (raises FileNotFoundError if missing)."""
        ...

    async def delete(self, key: str) -> bool:
        """Delete *key* if present, returning True if an object was removed."""
        ...

    async def exists(self, key: str) -> bool:
        """Return True if *key* exists in storage."""
        ...

    async def url(self, key: str, *, expires_in: int | None = None) -> str | None:
        """Return a public or presigned URL for *key*, or None if unavailable."""
        ...

    async def startup(self) -> None:
        """Initialize storage resources on application startup."""
        ...

    async def shutdown(self) -> None:
        """Release storage resources cleanly on application shutdown."""
        ...

    async def ping(self) -> bool:
        """Verify storage backend health/reachability."""
        ...
