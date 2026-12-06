"""Environment-driven StorageBackend factory supporting built-in and custom backends."""

from __future__ import annotations

import importlib
import inspect
from collections.abc import Callable
from typing import cast

from shetabpy.exceptions import ConfigurationError
from shetabpy.storage.filesystem import FilesystemStorageBackend
from shetabpy.storage.interfaces import StorageBackend, StorageConfig
from shetabpy.storage.memory import InMemoryStorageBackend
from shetabpy.storage.s3 import S3StorageBackend


def _load_custom_storage_backend(spec: str, config: StorageConfig) -> StorageBackend:
    if ":" not in spec:
        raise ConfigurationError(
            f"Unknown storage backend {spec!r}. Expected 'filesystem', 'memory', 's3', "
            "or a custom 'module.path:factory' entrypoint."
        )
    module_name, _, attr_path = spec.partition(":")
    if not module_name.strip() or not attr_path.strip():
        raise ConfigurationError(
            f"Invalid custom storage backend specification {spec!r}. "
            "Expected 'module.path:factory'."
        )
    try:
        module = importlib.import_module(module_name.strip())
    except ImportError as exc:
        raise ConfigurationError(
            f"Failed to import custom storage backend module {module_name!r}: {exc}"
        ) from exc

    target: object = module
    for part in attr_path.strip().split("."):
        target = getattr(target, part, None)
        if target is None:
            raise ConfigurationError(
                f"Custom storage backend {spec!r} could not resolve attribute {part!r}."
            )

    if isinstance(target, StorageBackend) and not callable(target):
        return target
    if not callable(target):
        raise ConfigurationError(
            f"Custom storage backend {spec!r} must be a callable or StorageBackend instance."
        )

    factory_fn = target
    try:
        sig = inspect.signature(factory_fn)
        params = [
            p
            for p in sig.parameters.values()
            if p.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.VAR_POSITIONAL,
            )
        ]
        factory_fn_typed = cast("Callable[..., object]", factory_fn)
        instance: object = factory_fn_typed(config) if params else factory_fn_typed()
    except Exception as exc:
        raise ConfigurationError(f"Custom storage backend factory {spec!r} failed: {exc}") from exc

    if not isinstance(instance, StorageBackend):
        raise ConfigurationError(
            f"Custom storage backend {spec!r} returned {instance!r}, which does not implement "
            "the StorageBackend protocol."
        )
    return instance


def create_storage_backend(config: StorageConfig | None = None) -> StorageBackend:
    """Instantiate a StorageBackend from *config* (or SHETAB_STORAGE_* env vars)."""
    resolved = config if config is not None else StorageConfig()
    raw_backend = resolved.backend.strip()
    if ":" in raw_backend:
        return _load_custom_storage_backend(raw_backend, resolved)

    normalized = raw_backend.lower()
    if normalized == "filesystem":
        return FilesystemStorageBackend(resolved)
    if normalized == "memory":
        return InMemoryStorageBackend(resolved)
    if normalized == "s3":
        return S3StorageBackend(resolved)

    raise ConfigurationError(
        f"Unknown storage backend {resolved.backend!r}. Expected 'filesystem', 'memory', "
        "'s3', or 'module.path:factory'."
    )
