"""Pluggable env-driven object storage layer (filesystem default, memory, S3/R2, custom)."""

from shetabpy.storage.factory import create_storage_backend
from shetabpy.storage.filesystem import FilesystemStorageBackend
from shetabpy.storage.interfaces import (
    ReadableBinaryStream,
    StorageBackend,
    StorageConfig,
    StorageData,
    StoredObject,
    build_public_url,
    normalize_storage_key,
)
from shetabpy.storage.memory import InMemoryStorageBackend
from shetabpy.storage.s3 import S3StorageBackend

__all__ = [
    "FilesystemStorageBackend",
    "InMemoryStorageBackend",
    "ReadableBinaryStream",
    "S3StorageBackend",
    "StorageBackend",
    "StorageConfig",
    "StorageData",
    "StoredObject",
    "build_public_url",
    "create_storage_backend",
    "normalize_storage_key",
]
