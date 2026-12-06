"""Optional S3-compatible StorageBackend (AWS S3, Cloudflare R2, MinIO via shetabpy[s3])."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import tempfile
from collections.abc import AsyncIterator, Callable
from typing import BinaryIO, Protocol, cast

from shetabpy.exceptions import ConfigurationError
from shetabpy.storage.interfaces import (
    ReadableBinaryStream,
    StorageConfig,
    StorageData,
    StoredObject,
    build_public_url,
    normalize_storage_key,
)


class _StreamingBody(Protocol):
    def read(self, amt: int | None = None) -> bytes: ...

    def close(self) -> None: ...


class _S3Client(Protocol):
    def put_object(
        self,
        *,
        Bucket: str,
        Key: str,
        Body: bytes,
        ContentType: str,
    ) -> dict[str, object]: ...

    def upload_fileobj(
        self,
        Fileobj: object,
        Bucket: str,
        Key: str,
        ExtraArgs: dict[str, object] | None = None,
    ) -> None: ...

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, object]: ...

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, object]: ...

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, object]: ...

    def head_bucket(self, *, Bucket: str) -> dict[str, object]: ...

    def generate_presigned_url(
        self,
        ClientMethod: str,
        *,
        Params: dict[str, object],
        ExpiresIn: int,
    ) -> str: ...


class _CountingReader:
    """Wrap a ReadableBinaryStream to count bytes and compute MD5 etag while streaming."""

    def __init__(self, stream: ReadableBinaryStream) -> None:
        self._stream = stream
        self._hasher = hashlib.md5(usedforsecurity=False)
        self.size = 0

    def read(self, size: int = -1) -> bytes:
        chunk = self._stream.read(size)
        if chunk:
            self._hasher.update(chunk)
            self.size += len(chunk)
        return chunk

    @property
    def etag(self) -> str:
        return self._hasher.hexdigest()


def _is_s3_not_found(exc: Exception) -> bool:
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    resp_map = cast("dict[str, object]", response)
    error_obj = resp_map.get("Error")
    if isinstance(error_obj, dict):
        code = str(cast("dict[str, object]", error_obj).get("Code", ""))
        if code in {"404", "NoSuchKey", "NotFound"}:
            return True
    meta_obj = resp_map.get("ResponseMetadata")
    if isinstance(meta_obj, dict):
        status = cast("dict[str, object]", meta_obj).get("HTTPStatusCode")
        if status == 404:
            return True
    return False


def _clean_etag(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().strip('"')
    return cleaned or None


class S3StorageBackend:
    """Lazy-imported boto3 S3-compatible StorageBackend offloaded via asyncio.to_thread."""

    def __init__(
        self,
        config: StorageConfig | None = None,
        *,
        client: object | None = None,
    ) -> None:
        self._config = config if config is not None else StorageConfig(backend="s3")
        self._prefix = self._config.key_prefix
        self._public_base_url = self._config.public_base_url
        self._client: _S3Client | None = cast("_S3Client | None", client)

    def _require_bucket(self) -> str:
        if not self._config.bucket:
            raise ConfigurationError(
                "SHETAB_STORAGE_BUCKET must be set when using SHETAB_STORAGE_BACKEND='s3'."
            )
        return self._config.bucket

    def _ensure_client(self) -> _S3Client:
        if self._client is not None:
            return self._client
        self._require_bucket()
        try:
            boto3 = importlib.import_module("boto3")
            botocore_config = importlib.import_module("botocore.config")
        except ImportError as exc:
            raise ConfigurationError(
                "S3 storage backend requires the optional `shetabpy[s3]` extra "
                "(`boto3>=1.35,<2`). Install it to use SHETAB_STORAGE_BACKEND='s3'."
            ) from exc

        kwargs: dict[str, object] = {"region_name": self._config.region}
        if self._config.endpoint_url is not None:
            kwargs["endpoint_url"] = self._config.endpoint_url
        if self._config.access_key_id is not None:
            kwargs["aws_access_key_id"] = self._config.access_key_id
        if self._config.secret_access_key is not None:
            kwargs["aws_secret_access_key"] = self._config.secret_access_key.get_secret_value()
        if self._config.force_path_style:
            config_cls = cast("Callable[..., object]", botocore_config.Config)
            kwargs["config"] = config_cls(s3={"addressing_style": "path"})

        client_factory = cast("Callable[..., _S3Client]", boto3.client)
        self._client = client_factory("s3", **kwargs)
        return self._client

    def _get_sync(self, client: _S3Client, bucket: str, full_key: str) -> bytes | None:
        try:
            resp = client.get_object(Bucket=bucket, Key=full_key)
        except Exception as exc:
            if _is_s3_not_found(exc):
                return None
            raise
        body = cast("_StreamingBody", resp["Body"])
        try:
            return body.read()
        finally:
            close_fn = getattr(body, "close", None)
            if callable(close_fn):
                close_fn()

    def _exists_sync(self, client: _S3Client, bucket: str, full_key: str) -> bool:
        try:
            client.head_object(Bucket=bucket, Key=full_key)
            return True
        except Exception as exc:
            if _is_s3_not_found(exc):
                return False
            raise

    def _delete_sync(self, client: _S3Client, bucket: str, full_key: str) -> bool:
        if not self._exists_sync(client, bucket, full_key):
            return False
        client.delete_object(Bucket=bucket, Key=full_key)
        return True

    def _ping_sync(self, client: _S3Client, bucket: str) -> bool:
        try:
            client.head_bucket(Bucket=bucket)
            return True
        except Exception:
            return False

    async def put(
        self,
        key: str,
        data: StorageData,
        *,
        content_type: str = "application/octet-stream",
    ) -> StoredObject:
        """Upload *data* to S3-compatible object storage under *key*."""
        full_key = normalize_storage_key(key, self._prefix)
        bucket = self._require_bucket()
        client = self._ensure_client()

        if isinstance(data, (bytes, bytearray, memoryview)):
            payload = bytes(data)
            resp = await asyncio.to_thread(
                client.put_object,
                Bucket=bucket,
                Key=full_key,
                Body=payload,
                ContentType=content_type,
            )
            size = len(payload)
            etag = (
                _clean_etag(resp.get("ETag"))
                or hashlib.md5(payload, usedforsecurity=False).hexdigest()
            )
        elif isinstance(data, ReadableBinaryStream):
            reader = _CountingReader(data)
            await asyncio.to_thread(
                client.upload_fileobj,
                reader,
                bucket,
                full_key,
                {"ContentType": content_type},
            )
            size = reader.size
            etag = reader.etag
        else:
            with tempfile.SpooledTemporaryFile(max_size=1_048_576, mode="w+b") as spooled:
                async for chunk in data:
                    if chunk:
                        await asyncio.to_thread(spooled.write, bytes(chunk))
                await asyncio.to_thread(spooled.seek, 0)
                reader = _CountingReader(cast("ReadableBinaryStream", cast("BinaryIO", spooled)))
                await asyncio.to_thread(
                    client.upload_fileobj,
                    reader,
                    bucket,
                    full_key,
                    {"ContentType": content_type},
                )
                size = reader.size
                etag = reader.etag

        return StoredObject(
            key=full_key,
            size=size,
            content_type=content_type,
            etag=etag,
            url=build_public_url(self._public_base_url, full_key),
        )

    async def get(self, key: str) -> bytes | None:
        """Download full object bytes for *key*, or None if missing."""
        full_key = normalize_storage_key(key, self._prefix)
        bucket = self._require_bucket()
        client = self._ensure_client()
        return await asyncio.to_thread(self._get_sync, client, bucket, full_key)

    async def stream(self, key: str, *, chunk_size: int = 65_536) -> AsyncIterator[bytes]:
        """Stream object bytes for *key* in chunks from S3-compatible storage."""
        if chunk_size < 1:
            raise ValueError("chunk_size must be >= 1.")
        full_key = normalize_storage_key(key, self._prefix)
        bucket = self._require_bucket()
        client = self._ensure_client()
        try:
            resp = await asyncio.to_thread(client.get_object, Bucket=bucket, Key=full_key)
        except Exception as exc:
            if _is_s3_not_found(exc):
                raise FileNotFoundError(f"Storage object {key!r} not found.") from exc
            raise
        body = cast("_StreamingBody", resp["Body"])
        try:
            while True:
                chunk = await asyncio.to_thread(body.read, chunk_size)
                if not chunk:
                    break
                yield chunk
        finally:
            close_fn = getattr(body, "close", None)
            if callable(close_fn):
                await asyncio.to_thread(close_fn)

    async def delete(self, key: str) -> bool:
        """Delete *key* if it exists, returning True when removed."""
        full_key = normalize_storage_key(key, self._prefix)
        bucket = self._require_bucket()
        client = self._ensure_client()
        return await asyncio.to_thread(self._delete_sync, client, bucket, full_key)

    async def exists(self, key: str) -> bool:
        """Return True if *key* exists in the configured bucket."""
        full_key = normalize_storage_key(key, self._prefix)
        bucket = self._require_bucket()
        client = self._ensure_client()
        return await asyncio.to_thread(self._exists_sync, client, bucket, full_key)

    async def url(self, key: str, *, expires_in: int | None = None) -> str | None:
        """Return public URL if configured (with expires_in=None) or a presigned GET URL."""
        full_key = normalize_storage_key(key, self._prefix)
        if self._public_base_url is not None and expires_in is None:
            return build_public_url(self._public_base_url, full_key)
        bucket = self._require_bucket()
        client = self._ensure_client()
        ttl = 3600 if expires_in is None else expires_in
        if ttl < 1:
            raise ValueError(f"Presigned URL expires_in must be >= 1 second, got {ttl}.")
        return await asyncio.to_thread(
            client.generate_presigned_url,
            "get_object",
            Params={"Bucket": bucket, "Key": full_key},
            ExpiresIn=ttl,
        )

    async def startup(self) -> None:
        """Initialize the S3 client lazily at application startup."""
        self._ensure_client()

    async def shutdown(self) -> None:
        """Close the S3 client on shutdown if supported."""
        if self._client is None:
            return
        close_fn = getattr(self._client, "close", None)
        if callable(close_fn):
            await asyncio.to_thread(cast("Callable[[], None]", close_fn))
        self._client = None

    async def ping(self) -> bool:
        """Verify bucket reachability via head_bucket."""
        bucket = self._require_bucket()
        client = self._ensure_client()
        return await asyncio.to_thread(self._ping_sync, client, bucket)
