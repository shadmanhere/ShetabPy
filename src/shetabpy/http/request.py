"""Lean raw ASGI 3.0 Request abstraction."""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping, Sequence
from typing import cast
from urllib.parse import parse_qs

from pydantic_core import from_json

from shetabpy.core.asgi import HTTPScope, Receive
from shetabpy.core.context import get_request_context
from shetabpy.exceptions import ClientDisconnect, HTTPException
from shetabpy.http.headers import Headers, parse_cookies
from shetabpy.http.multipart import MultipartFormData, parse_multipart_stream


def _parse_trusted_networks(
    trusted_proxies: Sequence[str],
) -> tuple[bool, tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]]:
    allow_all = False
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for raw in trusted_proxies:
        entry = raw.strip()
        if not entry:
            continue
        if entry == "*":
            allow_all = True
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            continue
    return (allow_all, tuple(networks))


def _ip_in_networks(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...],
) -> bool:
    return any(ip_obj in net for net in networks)


def _extract_forwarded_for_hops(header_value: str) -> list[str]:
    hops: list[str] = []
    for elem in header_value.split(","):
        for directive in elem.split(";"):
            part = directive.strip()
            if not part.lower().startswith("for="):
                continue
            raw_for = part[4:].strip()
            if len(raw_for) >= 2 and raw_for[0] == '"' and raw_for[-1] == '"':
                raw_for = raw_for[1:-1].strip()
            if raw_for.startswith("["):
                bracket_end = raw_for.find("]")
                if bracket_end != -1:
                    raw_for = raw_for[1:bracket_end]
            elif "." in raw_for and ":" in raw_for:
                raw_for = raw_for.split(":", 1)[0]
            if raw_for:
                hops.append(raw_for)
    return hops


def resolve_client_ip(
    scope: HTTPScope,
    headers: Headers,
    trusted_proxies: Sequence[str] = (),
) -> str | None:
    """Resolve client IP safely, trusting X-Forwarded-For / Forwarded only from trusted peers."""
    client = scope.get("client")
    peer_ip = client[0] if client is not None and client[0] else None
    if peer_ip is None:
        return None
    if not trusted_proxies:
        return peer_ip

    allow_all, networks = _parse_trusted_networks(trusted_proxies)
    try:
        peer_addr = ipaddress.ip_address(peer_ip)
    except ValueError:
        if not allow_all:
            return peer_ip
        peer_addr = None

    if not allow_all and (peer_addr is None or not _ip_in_networks(peer_addr, networks)):
        return peer_ip

    xff = headers.get("x-forwarded-for")
    raw_hops: list[str] = []
    if xff:
        raw_hops = [item.strip() for item in xff.split(",") if item.strip()]
    else:
        fwd = headers.get("forwarded")
        if fwd:
            raw_hops = _extract_forwarded_for_hops(fwd)

    if not raw_hops:
        return peer_ip

    if allow_all and not networks:
        for candidate in raw_hops:
            try:
                return str(ipaddress.ip_address(candidate))
            except ValueError:
                continue
        return peer_ip

    leftmost_valid: str | None = None
    for candidate in raw_hops:
        try:
            leftmost_valid = str(ipaddress.ip_address(candidate))
            break
        except ValueError:
            continue

    for candidate in reversed(raw_hops):
        try:
            ip_obj = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if not _ip_in_networks(ip_obj, networks):
            return str(ip_obj)

    return leftmost_valid if leftmost_valid is not None else peer_ip


class Request:
    """Lightweight ASGI 3.0 HTTP request wrapper with cached parsing."""

    __slots__ = (
        "_body",
        "_cookies",
        "_headers",
        "_max_body_bytes",
        "_path_params",
        "_query_multi",
        "_receive",
        "_scope",
        "_state",
        "_trusted_proxies",
    )

    def __init__(
        self,
        scope: HTTPScope,
        receive: Receive,
        *,
        path_params: Mapping[str, str] | None = None,
        max_body_bytes: int = 1_048_576,
        trusted_proxies: Sequence[str] | None = None,
    ) -> None:
        self._scope: HTTPScope = scope
        self._receive: Receive = receive
        self._path_params: dict[str, str] = dict(path_params) if path_params is not None else {}
        self._max_body_bytes: int = max_body_bytes
        self._trusted_proxies: tuple[str, ...] | None = (
            tuple(trusted_proxies) if trusted_proxies is not None else None
        )
        self._headers: Headers | None = None
        self._query_multi: dict[str, list[str]] | None = None
        self._cookies: dict[str, str] | None = None
        self._body: bytes | None = None
        self._state: dict[str, object] = {}

    @property
    def scope(self) -> HTTPScope:
        """Return the underlying ASGI HTTPScope."""
        return self._scope

    @property
    def method(self) -> str:
        """Return the HTTP method (e.g. GET, POST)."""
        return self._scope["method"]

    @property
    def path(self) -> str:
        """Return the HTTP request path."""
        return self._scope["path"]

    @property
    def scheme(self) -> str:
        """Return the request URL scheme (default 'http')."""
        return self._scope.get("scheme", "http")

    @property
    def http_version(self) -> str:
        """Return the ASGI HTTP protocol version."""
        return self._scope["http_version"]

    @property
    def client(self) -> tuple[str, int] | None:
        """Return the client (host, port) tuple if supplied by the server."""
        return self._scope.get("client")

    @property
    def client_ip(self) -> str | None:
        """Return the effective client IP, honoring forwarded headers only from trusted proxies."""
        proxies = self._trusted_proxies
        if proxies is None:
            ctx = get_request_context()
            proxies = ctx.trusted_proxies if ctx is not None else ()
        return resolve_client_ip(self._scope, self.headers, proxies)

    @property
    def path_params(self) -> dict[str, str]:
        """Return matched route path parameters."""
        return self._path_params

    @property
    def state(self) -> dict[str, object]:
        """Return a per-request mutable state mapping."""
        return self._state

    @property
    def headers(self) -> Headers:
        """Return a case-insensitive Headers view over request headers."""
        if self._headers is None:
            self._headers = Headers(self._scope.get("headers", ()))
        return self._headers

    def _ensure_query(self) -> dict[str, list[str]]:
        if self._query_multi is None:
            raw_qs = self._scope.get("query_string", b"")
            self._query_multi = (
                parse_qs(raw_qs.decode("latin-1"), keep_blank_values=True) if raw_qs else {}
            )
        return self._query_multi

    @property
    def query_params(self) -> dict[str, str]:
        """Return single-value query parameters (last value wins)."""
        return {key: values[-1] for key, values in self._ensure_query().items() if values}

    def query_param_list(self, name: str) -> list[str]:
        """Return all values for query parameter *name*."""
        return list(self._ensure_query().get(name, ()))

    @property
    def cookies(self) -> dict[str, str]:
        """Return parsed cookies from the Cookie header."""
        if self._cookies is None:
            self._cookies = parse_cookies(self.headers.get("cookie"))
        return self._cookies

    async def body(self) -> bytes:
        """Read and cache the full request body while enforcing max_body_bytes."""
        if self._body is not None:
            return self._body

        chunks: list[bytes] = []
        total = 0
        while True:
            event = await self._receive()
            event_type = event.get("type")
            if event_type == "http.disconnect":
                raise ClientDisconnect("Client disconnected while reading request body.")
            if event_type != "http.request":
                continue
            raw_chunk = event.get("body", b"")
            chunk = raw_chunk if isinstance(raw_chunk, bytes) else b""
            total += len(chunk)
            if total > self._max_body_bytes:
                raise HTTPException(
                    413,
                    "Request body exceeds maximum allowed size.",
                    error_code="payload_too_large",
                )
            if chunk:
                chunks.append(chunk)
            if not event.get("more_body", False):
                break

        self._body = b"".join(chunks)
        return self._body

    async def text(self, encoding: str = "utf-8") -> str:
        """Decode the request body as text."""
        raw = await self.body()
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError as exc:
            raise HTTPException(
                400,
                "Request body is not valid UTF-8 text.",
                error_code="invalid_encoding",
            ) from exc

    async def json(self) -> object:
        """Parse the JSON request body using pydantic_core."""
        raw = await self.body()
        if not raw:
            raise HTTPException(400, "Request JSON body is empty.", error_code="invalid_json")
        try:
            return cast("object", from_json(raw))
        except ValueError as exc:
            raise HTTPException(
                400,
                "Invalid JSON request body.",
                error_code="invalid_json",
            ) from exc

    async def form_multi(self) -> dict[str, list[str]]:
        """Parse an application/x-www-form-urlencoded body preserving multi-values."""
        content_type = self.headers.get("content-type", "")
        media_type = content_type.split(";", 1)[0].strip().lower()
        if media_type and media_type != "application/x-www-form-urlencoded":
            raise HTTPException(
                415,
                f"Expected 'application/x-www-form-urlencoded', got {media_type!r}.",
                error_code="unsupported_media_type",
            )
        raw_text = await self.text()
        if not raw_text:
            return {}
        return parse_qs(raw_text, keep_blank_values=True)

    async def form(self) -> dict[str, str]:
        """Parse an application/x-www-form-urlencoded body (last value wins)."""
        multi = await self.form_multi()
        return {key: values[-1] for key, values in multi.items() if values}

    async def multipart(
        self,
        *,
        max_parts: int = 1000,
        max_part_header_bytes: int = 16_384,
        spool_threshold: int = 1_048_576,
    ) -> MultipartFormData:
        """Stream and parse a multipart/form-data body into fields and UploadedFile objects."""
        return await parse_multipart_stream(
            self.headers.get("content-type", ""),
            self._receive,
            max_body_bytes=self._max_body_bytes,
            max_parts=max_parts,
            max_part_header_bytes=max_part_header_bytes,
            spool_threshold=spool_threshold,
        )
