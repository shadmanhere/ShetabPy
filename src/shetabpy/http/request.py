"""Lean raw ASGI 3.0 Request abstraction."""

from __future__ import annotations

from collections.abc import Mapping
from typing import cast
from urllib.parse import parse_qs

from pydantic_core import from_json

from shetabpy.core.asgi import HTTPScope, Receive
from shetabpy.exceptions import ClientDisconnect, HTTPException
from shetabpy.http.headers import Headers, parse_cookies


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
    )

    def __init__(
        self,
        scope: HTTPScope,
        receive: Receive,
        *,
        path_params: Mapping[str, str] | None = None,
        max_body_bytes: int = 1_048_576,
    ) -> None:
        self._scope: HTTPScope = scope
        self._receive: Receive = receive
        self._path_params: dict[str, str] = dict(path_params) if path_params is not None else {}
        self._max_body_bytes: int = max_body_bytes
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
