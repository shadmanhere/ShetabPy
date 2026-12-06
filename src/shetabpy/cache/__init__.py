"""Pluggable, env-driven server-side caching (@Cache, CacheConfig, CacheBackend)."""

from shetabpy.cache.decorators import (
    Cache,
    CacheDecorator,
    SingleFlight,
    build_route_cache_key,
    decode_cached_http_response,
    encode_cached_http_response,
    get_server_cache_metadata,
    wrap_route_handler_with_cache,
    wrap_service_cached_methods,
)
from shetabpy.cache.factory import create_cache_backend
from shetabpy.cache.filesystem import FilesystemCacheBackend
from shetabpy.cache.interfaces import CacheBackend, CacheConfig, NoopCacheBackend
from shetabpy.cache.memory import InMemoryCacheBackend
from shetabpy.cache.redis import RedisCacheBackend

__all__ = [
    "Cache",
    "CacheBackend",
    "CacheConfig",
    "CacheDecorator",
    "FilesystemCacheBackend",
    "InMemoryCacheBackend",
    "NoopCacheBackend",
    "RedisCacheBackend",
    "SingleFlight",
    "build_route_cache_key",
    "create_cache_backend",
    "decode_cached_http_response",
    "encode_cached_http_response",
    "get_server_cache_metadata",
    "wrap_route_handler_with_cache",
    "wrap_service_cached_methods",
]
