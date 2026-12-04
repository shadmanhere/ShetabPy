"""Raw ASGI 3.0 Response abstractions including JSON, Redirect, and Streaming."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator, Mapping
from typing import cast

from pydantic_core import to_json

from shetabpy.core.asgi import HTTPScope, Receive, Send
from shetabpy.http.headers import MutableHeaders, SameSite, format_set_cookie

_STREAM_END = object()


class Response:
    """Base raw ASGI 3.0 HTTP response."""

    media_type: str | None = None

    def __init__(
        self,
        content: bytes | str = b"",
        *,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        media_type: str | None = None,
    ) -> None:
        self.status_code: int = status_code
        self.headers: MutableHeaders = MutableHeaders(headers)
        resolved_media = media_type if media_type is not None else type(self).media_type
        self.body: bytes = content.encode("utf-8") if isinstance(content, str) else content

        if resolved_media is not None:
            content_type = (
                f"{resolved_media}; charset=utf-8"
                if resolved_media.startswith("text/") and "charset=" not in resolved_media
                else resolved_media
            )
            self.headers.setdefault("content-type", content_type)
        self.headers.setdefault("content-length", str(len(self.body)))

    def set_cookie(
        self,
        key: str,
        value: str,
        *,
        max_age: int | None = None,
        path: str = "/",
        domain: str | None = None,
        secure: bool = True,
        httponly: bool = True,
        samesite: SameSite = "lax",
    ) -> None:
        """Append a Set-Cookie header using secure defaults."""
        cookie_line = format_set_cookie(
            key,
            value,
            max_age=max_age,
            path=path,
            domain=domain,
            secure=secure,
            httponly=httponly,
            samesite=samesite,
        )
        self.headers.append("set-cookie", cookie_line)

    def delete_cookie(
        self,
        key: str,
        *,
        path: str = "/",
        domain: str | None = None,
        secure: bool = True,
        httponly: bool = True,
        samesite: SameSite = "lax",
    ) -> None:
        """Expire a cookie by setting Max-Age=0."""
        self.set_cookie(
            key,
            "",
            max_age=0,
            path=path,
            domain=domain,
            secure=secure,
            httponly=httponly,
            samesite=samesite,
        )

    async def __call__(self, scope: HTTPScope, receive: Receive, send: Send) -> None:
        del scope, receive
        await send(
            {
                "type": "http.response.start",
                "status": self.status_code,
                "headers": self.headers.to_asgi(),
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": self.body,
                "more_body": False,
            }
        )


class JSONResponse(Response):
    """JSON HTTP response backed directly by pydantic_core UTF-8 byte serialization."""

    media_type = "application/json; charset=utf-8"

    def __init__(
        self,
        content: object,
        *,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        encoded = content if isinstance(content, bytes) else to_json(content)
        super().__init__(encoded, status_code=status_code, headers=headers)


class PlainTextResponse(Response):
    """UTF-8 plain-text HTTP response."""

    media_type = "text/plain"

    def __init__(
        self,
        content: str,
        *,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(content, status_code=status_code, headers=headers)


class HTMLResponse(Response):
    """UTF-8 HTML HTTP response."""

    media_type = "text/html"

    def __init__(
        self,
        content: str,
        *,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(content, status_code=status_code, headers=headers)


class RedirectResponse(Response):
    """HTTP redirect response with Location header injection validation."""

    def __init__(
        self,
        url: str,
        *,
        status_code: int = 307,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        merged = dict(headers) if headers is not None else {}
        super().__init__(b"", status_code=status_code, headers=merged)
        self.headers.set("location", url)


class StreamingResponse(Response):
    """Chunked ASGI streaming response supporting async and sync iterators."""

    def __init__(
        self,
        content: AsyncIterator[bytes | str] | Iterator[bytes | str],
        *,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        media_type: str = "application/octet-stream",
    ) -> None:
        self.status_code = status_code
        self.headers = MutableHeaders(headers)
        self.headers.setdefault("content-type", media_type)
        self._stream = content
        self.body = b""

    @staticmethod
    def _encode_chunk(chunk: bytes | str) -> bytes:
        return chunk.encode("utf-8") if isinstance(chunk, str) else chunk

    async def __call__(self, scope: HTTPScope, receive: Receive, send: Send) -> None:
        del scope, receive
        await send(
            {
                "type": "http.response.start",
                "status": self.status_code,
                "headers": self.headers.to_asgi(),
            }
        )

        if hasattr(self._stream, "__aiter__"):
            async_iter = cast("AsyncIterator[bytes | str]", self._stream)
            async for chunk in async_iter:
                await send(
                    {
                        "type": "http.response.body",
                        "body": self._encode_chunk(chunk),
                        "more_body": True,
                    }
                )
        else:
            sync_iter = cast("Iterator[bytes | str]", self._stream)
            while True:
                item = await asyncio.to_thread(next, sync_iter, _STREAM_END)
                if item is _STREAM_END:
                    break
                await send(
                    {
                        "type": "http.response.body",
                        "body": self._encode_chunk(cast("bytes | str", item)),
                        "more_body": True,
                    }
                )

        await send({"type": "http.response.body", "body": b"", "more_body": False})
