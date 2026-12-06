"""Environment-driven CacheBackend factory supporting built-in and custom backends."""

from __future__ import annotations

import importlib
import inspect
from collections.abc import Callable
from typing import cast

from shetabpy.cache.filesystem import FilesystemCacheBackend
from shetabpy.cache.interfaces import CacheBackend, CacheConfig, NoopCacheBackend
from shetabpy.cache.memory import InMemoryCacheBackend
from shetabpy.cache.redis import RedisCacheBackend
from shetabpy.exceptions import ConfigurationError


def _load_custom_cache_backend(spec: str, config: CacheConfig) -> CacheBackend:
    if ":" not in spec:
        raise ConfigurationError(
            f"Unknown cache backend {spec!r}. Expected 'filesystem', 'memory', 'redis', "
            "'noop', or a custom 'module.path:factory' entrypoint."
        )
    module_name, _, attr_path = spec.partition(":")
    if not module_name.strip() or not attr_path.strip():
        raise ConfigurationError(
            f"Invalid custom cache backend specification {spec!r}. Expected 'module.path:factory'."
        )
    try:
        module = importlib.import_module(module_name.strip())
    except ImportError as exc:
        raise ConfigurationError(
            f"Failed to import custom cache backend module {module_name!r}: {exc}"
        ) from exc

    target: object = module
    for part in attr_path.strip().split("."):
        target = getattr(target, part, None)
        if target is None:
            raise ConfigurationError(
                f"Custom cache backend {spec!r} could not resolve attribute {part!r}."
            )

    if isinstance(target, CacheBackend) and not callable(target):
        return target
    if not callable(target):
        raise ConfigurationError(
            f"Custom cache backend {spec!r} must be a callable or CacheBackend instance."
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
        raise ConfigurationError(f"Custom cache backend factory {spec!r} failed: {exc}") from exc

    if not isinstance(instance, CacheBackend):
        raise ConfigurationError(
            f"Custom cache backend {spec!r} returned {instance!r}, which does not implement "
            "the CacheBackend protocol."
        )
    return instance


def create_cache_backend(config: CacheConfig | None = None) -> CacheBackend:
    """Instantiate a CacheBackend from *config* (or SHETAB_CACHE_* env vars)."""
    resolved = config if config is not None else CacheConfig()
    raw_backend = resolved.backend.strip()
    if ":" in raw_backend:
        return _load_custom_cache_backend(raw_backend, resolved)

    normalized = raw_backend.lower()
    if normalized == "filesystem":
        return FilesystemCacheBackend(resolved)
    if normalized == "memory":
        return InMemoryCacheBackend(resolved)
    if normalized == "redis":
        return RedisCacheBackend(resolved)
    if normalized == "noop":
        return NoopCacheBackend(resolved)

    raise ConfigurationError(
        f"Unknown cache backend {resolved.backend!r}. Expected 'filesystem', 'memory', "
        "'redis', 'noop', or 'module.path:factory'."
    )
