"""Metadata-only @Cache decorator, SingleFlight stampede protection, and ASGI/service wrappers."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import struct
from collections.abc import Awaitable, Callable, Sequence
from functools import wraps
from typing import Protocol, cast, get_type_hints, overload

from pydantic import TypeAdapter

from shetabpy.cache.interfaces import CacheBackend, CacheConfig
from shetabpy.core.asgi import ASGIHeader, HTTPScope, Receive, Send
from shetabpy.core.metadata import (
    SERVER_CACHE_META_ATTR,
    ServerCacheMetadata,
    get_server_cache_metadata,
)
from shetabpy.exceptions import RouteValidationError
from shetabpy.http.headers import Headers
from shetabpy.http.request import Request

_RESPONSE_MAGIC = b"SHR1"
_RESPONSE_HEADER_STRUCT = struct.Struct(">4sHI")
_CACHE_LOGGER = logging.getLogger("shetabpy.cache")


class CacheDecorator(Protocol):
    """Protocol preserving the decorated route or service method's exact static type."""

    def __call__[TFunc: Callable[..., object]](self, func: TFunc) -> TFunc: ...


@overload
def Cache[TFunc: Callable[..., object]](func: TFunc, /) -> TFunc: ...


@overload
def Cache(
    func: None = None,
    /,
    *,
    ttl: int | None = None,
    key: str | Callable[..., str] | None = None,
    vary: Sequence[str] = (),
    namespace: str | None = None,
    condition: Callable[..., bool] | None = None,
) -> CacheDecorator: ...


def Cache(
    func: Callable[..., object] | None = None,
    /,
    *,
    ttl: int | None = None,
    key: str | Callable[..., str] | None = None,
    vary: Sequence[str] = (),
    namespace: str | None = None,
    condition: Callable[..., bool] | None = None,
) -> Callable[..., object] | CacheDecorator:
    """Attach immutable ServerCacheMetadata to a route handler or @Service async method."""
    if ttl is not None:
        raw_ttl = cast("object", ttl)
        if isinstance(raw_ttl, bool) or not isinstance(raw_ttl, int) or raw_ttl < 1:
            raise RouteValidationError(f"@Cache ttl must be a positive integer, got {ttl!r}.")

    if key is not None:
        raw_key = cast("object", key)
        if not isinstance(raw_key, str) and not callable(raw_key):
            raise RouteValidationError(f"@Cache key must be a string or callable, got {key!r}.")
        if isinstance(raw_key, str) and not raw_key.strip():
            raise RouteValidationError("@Cache key string must not be empty.")

    raw_vary = cast("object", vary)
    if isinstance(raw_vary, (str, bytes)) or not isinstance(raw_vary, Sequence):
        raise RouteValidationError("@Cache vary must be a sequence of HTTP header names.")
    normalized_vary: list[str] = []
    for item in cast("Sequence[object]", raw_vary):
        if not isinstance(item, str) or not item.strip():
            raise RouteValidationError(
                f"Invalid @Cache vary header name {item!r}. Expected a non-empty string."
            )
        lowered = item.strip().lower()
        if lowered not in normalized_vary:
            normalized_vary.append(lowered)

    if namespace is not None:
        raw_ns = cast("object", namespace)
        if not isinstance(raw_ns, str) or not raw_ns.strip():
            raise RouteValidationError("@Cache namespace must be a non-empty string.")
        normalized_ns: str | None = raw_ns.strip()
    else:
        normalized_ns = None

    if condition is not None and not callable(condition):
        raise RouteValidationError("@Cache condition must be callable.")

    meta = ServerCacheMetadata(
        ttl=ttl,
        key=key,
        vary=tuple(normalized_vary),
        namespace=normalized_ns,
        condition=condition,
    )

    def decorator[TFunc: Callable[..., object]](target: TFunc) -> TFunc:
        setattr(target, SERVER_CACHE_META_ATTR, meta)
        return target

    if func is not None:
        return decorator(func)
    return decorator


class SingleFlight:
    """In-process per-key asyncio lock coalescing to prevent cache stampedes."""

    def __init__(self) -> None:
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}

    def acquire(self, key: str) -> _SingleFlightContext:
        return _SingleFlightContext(self, key)

    def _checkout(self, key: str) -> asyncio.Lock:
        entry = self._locks.get(key)
        if entry is None:
            lock = asyncio.Lock()
            self._locks[key] = (lock, 1)
            return lock
        lock, count = entry
        self._locks[key] = (lock, count + 1)
        return lock

    def _release_ref(self, key: str) -> None:
        entry = self._locks.get(key)
        if entry is None:
            return
        lock, count = entry
        if count <= 1:
            self._locks.pop(key, None)
        else:
            self._locks[key] = (lock, count - 1)


class _SingleFlightContext:
    def __init__(self, pool: SingleFlight, key: str) -> None:
        self._pool = pool
        self._key = key
        self._lock: asyncio.Lock | None = None

    async def __aenter__(self) -> asyncio.Lock:
        lock = self._pool._checkout(self._key)  # pyright: ignore[reportPrivateUsage]
        self._lock = lock
        await lock.acquire()
        return lock

    async def __aexit__(self, *exc_info: object) -> None:
        del exc_info
        if self._lock is not None and self._lock.locked():
            self._lock.release()
        self._pool._release_ref(self._key)  # pyright: ignore[reportPrivateUsage]


def encode_cached_http_response(
    status_code: int,
    headers: Sequence[ASGIHeader],
    body: bytes,
) -> bytes:
    """Serialize an HTTP status, headers, and body into a compact binary envelope."""
    header_payload = json.dumps(
        [[k.decode("latin-1"), v.decode("latin-1")] for k, v in headers],
        separators=(",", ":"),
    ).encode("utf-8")
    return (
        _RESPONSE_HEADER_STRUCT.pack(_RESPONSE_MAGIC, status_code, len(header_payload))
        + header_payload
        + body
    )


def decode_cached_http_response(raw: bytes) -> tuple[int, list[ASGIHeader], bytes] | None:
    """Deserialize an HTTP response envelope, returning None if invalid or corrupt."""
    if len(raw) < _RESPONSE_HEADER_STRUCT.size:
        return None
    magic, status_code, header_len = _RESPONSE_HEADER_STRUCT.unpack_from(raw, 0)
    if magic != _RESPONSE_MAGIC:
        return None
    header_end = _RESPONSE_HEADER_STRUCT.size + header_len
    if len(raw) < header_end:
        return None
    try:
        parsed_headers = json.loads(raw[_RESPONSE_HEADER_STRUCT.size : header_end].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed_headers, list):
        return None
    headers: list[ASGIHeader] = []
    for pair in cast("list[object]", parsed_headers):
        if not isinstance(pair, list):
            return None
        pair_items = cast("list[object]", pair)
        if (
            len(pair_items) != 2
            or not isinstance(pair_items[0], str)
            or not isinstance(pair_items[1], str)
        ):
            return None
        headers.append((pair_items[0].encode("latin-1"), pair_items[1].encode("latin-1")))
    return (status_code, headers, raw[header_end:])


def _callable_accepts_arg(fn: Callable[..., object]) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return any(
        p.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.VAR_POSITIONAL,
        )
        for p in sig.parameters.values()
    )


def build_route_cache_key(
    meta: ServerCacheMetadata,
    *,
    default_namespace: str,
    scope: HTTPScope,
    receive: Receive,
    path_params: dict[str, str],
    key_accepts_request: bool,
) -> str:
    """Build a deterministic cache key for an HTTP route request."""
    ns = meta.namespace or default_namespace
    vary_suffix = ""
    if meta.vary:
        req_headers = Headers(scope.get("headers", ()))
        vary_pairs = [(h, req_headers.get(h) or "") for h in meta.vary]
        vary_suffix = "|v=" + json.dumps(vary_pairs, separators=(",", ":"))

    if isinstance(meta.key, str):
        base = meta.key.format(**path_params) if path_params and "{" in meta.key else meta.key
        return f"route:{ns}:{base}{vary_suffix}"

    if callable(meta.key):
        if key_accepts_request:
            req = Request(scope, receive, path_params=path_params)
            custom = meta.key(req)
        else:
            custom = meta.key()
        return f"route:{ns}:{custom}{vary_suffix}"

    method = "GET" if scope["method"] == "HEAD" else scope["method"]
    raw_qs = scope.get("query_string", b"").decode("latin-1")
    return f"route:{ns}:{method}:{scope['path']}?{raw_qs}{vary_suffix}"


_RouteDispatch = Callable[[HTTPScope, Receive, Send, dict[str, str]], Awaitable[None]]


def wrap_route_handler_with_cache(
    route_handler: _RouteDispatch,
    meta: ServerCacheMetadata,
    cache_backend: CacheBackend,
    cache_config: CacheConfig,
    *,
    default_namespace: str,
) -> _RouteDispatch:
    """Wrap a compiled route dispatch callable with single-flight response caching."""
    flight = SingleFlight()
    ttl = meta.ttl if meta.ttl is not None else cache_config.default_ttl
    fail_open = cache_config.fail_open
    key_accepts_req = callable(meta.key) and _callable_accepts_arg(meta.key)
    cond_accepts_req = meta.condition is not None and _callable_accepts_arg(meta.condition)

    async def _send_decoded(
        send: Send,
        decoded: tuple[int, list[ASGIHeader], bytes],
        *,
        is_head: bool,
    ) -> None:
        status_code, headers, body = decoded
        await send(
            {
                "type": "http.response.start",
                "status": status_code,
                "headers": headers,
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": b"" if is_head else body,
                "more_body": False,
            }
        )

    async def _try_get(cache_key: str) -> tuple[int, list[ASGIHeader], bytes] | None:
        try:
            cached_raw = await cache_backend.get(cache_key)
        except Exception as exc:
            if not fail_open:
                raise
            _CACHE_LOGGER.warning(
                "Cache get failed for key %r (fail_open=True): %s",
                cache_key,
                exc,
            )
            return None
        if cached_raw is None:
            return None
        return decode_cached_http_response(cached_raw)

    async def _try_set(cache_key: str, payload: bytes) -> None:
        try:
            await cache_backend.set(cache_key, payload, ttl=ttl)
        except Exception as exc:
            if not fail_open:
                raise
            _CACHE_LOGGER.warning(
                "Cache set failed for key %r (fail_open=True): %s",
                cache_key,
                exc,
            )

    async def _cached_dispatch(
        scope: HTTPScope,
        receive: Receive,
        send: Send,
        path_params: dict[str, str],
    ) -> None:
        if meta.condition is not None:
            should_cache = (
                meta.condition(Request(scope, receive, path_params=path_params))
                if cond_accepts_req
                else meta.condition()
            )
            if not should_cache:
                await route_handler(scope, receive, send, path_params)
                return

        cache_key = build_route_cache_key(
            meta,
            default_namespace=default_namespace,
            scope=scope,
            receive=receive,
            path_params=path_params,
            key_accepts_request=key_accepts_req,
        )
        is_head = scope["method"] == "HEAD"

        decoded = await _try_get(cache_key)
        if decoded is not None:
            await _send_decoded(send, decoded, is_head=is_head)
            return

        async with flight.acquire(cache_key):
            decoded = await _try_get(cache_key)
            if decoded is not None:
                await _send_decoded(send, decoded, is_head=is_head)
                return

            captured_status: int | None = None
            captured_headers: list[ASGIHeader] = []
            body_chunks: list[bytes] = []
            can_cache = not is_head

            async def _capturing_send(message: dict[str, object]) -> None:
                nonlocal captured_status, captured_headers, can_cache
                msg_type = message.get("type")
                if msg_type == "http.response.start":
                    raw_status = message.get("status")
                    if isinstance(raw_status, int):
                        captured_status = raw_status
                    raw_headers = cast("list[ASGIHeader]", message.get("headers", []))
                    captured_headers = list(raw_headers)
                    if captured_status is None or not (200 <= captured_status < 300):
                        can_cache = False
                elif msg_type == "http.response.body" and can_cache:
                    chunk = message.get("body", b"")
                    if isinstance(chunk, bytes) and chunk:
                        body_chunks.append(chunk)
                await send(message)

            await route_handler(scope, receive, _capturing_send, path_params)
            if can_cache and captured_status is not None:
                encoded = encode_cached_http_response(
                    captured_status,
                    captured_headers,
                    b"".join(body_chunks),
                )
                await _try_set(cache_key, encoded)

    return _cached_dispatch


def _build_service_method_key(
    meta: ServerCacheMetadata,
    *,
    default_namespace: str,
    args: tuple[object, ...],
    kwargs: dict[str, object],
) -> str:
    ns = meta.namespace or default_namespace
    if isinstance(meta.key, str):
        return f"svc:{ns}:{meta.key}"
    if callable(meta.key):
        return f"svc:{ns}:{meta.key(*args, **kwargs)}"
    raw_key = repr((args, tuple(sorted(kwargs.items()))))
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:32]
    return f"svc:{ns}:{digest}"


def wrap_service_cached_methods(
    instance: object,
    cache_backend: CacheBackend,
    cache_config: CacheConfig,
) -> None:
    """Bind single-flight caching wrappers onto @Service methods decorated with @Cache."""
    cls = type(instance)
    for attr_name, raw_attr in cls.__dict__.items():
        if not callable(raw_attr):
            continue
        meta = get_server_cache_metadata(raw_attr)
        if meta is None:
            continue
        if not inspect.iscoroutinefunction(raw_attr):
            raise RouteValidationError(
                f"@Cache on service method {cls.__qualname__}.{attr_name} "
                "requires an async def method."
            )

        try:
            hints = get_type_hints(raw_attr, include_extras=True)
        except Exception:
            hints = {}
        ret_type = hints.get("return", object)
        adapter: TypeAdapter[object] = TypeAdapter(cast("type[object]", ret_type))
        flight = SingleFlight()
        ttl = meta.ttl if meta.ttl is not None else cache_config.default_ttl
        fail_open = cache_config.fail_open
        default_ns = f"{cls.__module__}.{cls.__qualname__}.{attr_name}"
        bound_fn = cast("Callable[..., Awaitable[object]]", getattr(instance, attr_name))

        @wraps(raw_attr)
        async def _cached_method(
            *args: object,
            _meta: ServerCacheMetadata = meta,
            _bound_fn: Callable[..., Awaitable[object]] = bound_fn,
            _adapter: TypeAdapter[object] = adapter,
            _flight: SingleFlight = flight,
            _ttl: int = ttl,
            _fail_open: bool = fail_open,
            _default_ns: str = default_ns,
            **kwargs: object,
        ) -> object:
            if _meta.condition is not None and not _meta.condition(*args, **kwargs):
                return await _bound_fn(*args, **kwargs)

            cache_key = _build_service_method_key(
                _meta,
                default_namespace=_default_ns,
                args=args,
                kwargs=kwargs,
            )

            async def _read() -> tuple[bool, object]:
                try:
                    raw_val = await cache_backend.get(cache_key)
                except Exception as exc:
                    if not _fail_open:
                        raise
                    _CACHE_LOGGER.warning(
                        "Service cache get failed for key %r (fail_open=True): %s",
                        cache_key,
                        exc,
                    )
                    return (False, None)
                if raw_val is None:
                    return (False, None)
                try:
                    return (True, _adapter.validate_json(raw_val))
                except Exception:
                    return (False, None)

            hit, cached_val = await _read()
            if hit:
                return cached_val

            async with _flight.acquire(cache_key):
                hit, cached_val = await _read()
                if hit:
                    return cached_val
                result = await _bound_fn(*args, **kwargs)
                try:
                    encoded = _adapter.dump_json(result)
                    await cache_backend.set(cache_key, encoded, ttl=_ttl)
                except Exception as exc:
                    if not _fail_open:
                        raise
                    _CACHE_LOGGER.warning(
                        "Service cache set failed for key %r (fail_open=True): %s",
                        cache_key,
                        exc,
                    )
                return result

        setattr(instance, attr_name, _cached_method)
