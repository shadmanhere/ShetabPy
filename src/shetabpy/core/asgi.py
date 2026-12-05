"""Raw ASGI 3.0 protocol types and low-level response helpers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Literal, NotRequired, TypedDict, TypeGuard

ASGIHeader = tuple[bytes, bytes]
ASGIHeaders = Sequence[ASGIHeader]


class ASGIVersionInfo(TypedDict):
    """ASGI version metadata dictionary inside an ASGI scope."""

    version: str
    spec_version: NotRequired[str]


class HTTPScope(TypedDict):
    """Typed representation of an ASGI HTTP connection scope."""

    type: Literal["http"]
    asgi: NotRequired[ASGIVersionInfo]
    http_version: str
    method: str
    scheme: NotRequired[str]
    path: str
    raw_path: NotRequired[bytes]
    query_string: bytes
    root_path: NotRequired[str]
    headers: Iterable[ASGIHeader]
    client: NotRequired[tuple[str, int] | None]
    server: NotRequired[tuple[str, int | None] | None]


class LifespanScope(TypedDict):
    """Typed representation of an ASGI Lifespan scope."""

    type: Literal["lifespan"]
    asgi: NotRequired[ASGIVersionInfo]


Scope = HTTPScope | LifespanScope | Mapping[str, object]
ASGIEvent = Mapping[str, object]
Receive = Callable[[], Awaitable[ASGIEvent]]
Send = Callable[[dict[str, object]], Awaitable[None]]
HTTPHandler = Callable[[HTTPScope, Receive, Send], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


def is_http_scope(scope: Scope) -> TypeGuard[HTTPScope]:
    """Return True if *scope* is a valid ASGI HTTP scope."""
    return (
        scope.get("type") == "http"
        and isinstance(scope.get("method"), str)
        and isinstance(scope.get("path"), str)
    )


def is_lifespan_scope(scope: Scope) -> TypeGuard[LifespanScope]:
    """Return True if *scope* is a valid ASGI Lifespan scope."""
    return scope.get("type") == "lifespan"


def reject_header_control_chars(value: str, label: str) -> str:
    """Reject CR, LF, and NUL control characters in HTTP header components."""
    if "\r" in value or "\n" in value or "\x00" in value:
        raise ValueError(f"Invalid control character in {label}.")
    return value


def encode_headers(headers: Mapping[str, str] | None) -> tuple[ASGIHeader, ...]:
    """Encode string HTTP headers into lowercased latin-1 ASGI header tuples."""
    if not headers:
        return ()
    encoded: list[ASGIHeader] = []
    for raw_name, raw_value in headers.items():
        reject_header_control_chars(raw_name, "header name")
        clean_name = raw_name.strip().lower()
        if not clean_name:
            raise ValueError("Header name must not be empty.")
        clean_value = reject_header_control_chars(raw_value, "header value")
        encoded.append((clean_name.encode("latin-1"), clean_value.encode("latin-1")))
    return tuple(encoded)


def extract_header(scope: HTTPScope, header_name: bytes) -> str | None:
    """Return the decoded value of the first matching header in *scope*, or None."""
    target = header_name.lower()
    for name, value in scope.get("headers", ()):
        if name.lower() == target:
            return value.decode("latin-1")
    return None


async def send_bytes(
    send: Send,
    status: int,
    body: bytes,
    *,
    content_type: bytes = b"application/octet-stream",
    extra_headers: ASGIHeaders = (),
) -> None:
    """Send a complete raw ASGI HTTP response from pre-encoded bytes."""
    headers: list[ASGIHeader] = [
        (b"content-type", content_type),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    headers.extend(extra_headers)
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


async def send_json_bytes(
    send: Send,
    status: int,
    body: bytes,
    *,
    extra_headers: ASGIHeaders = (),
) -> None:
    """Send a JSON ASGI response from pre-serialized UTF-8 bytes."""
    if not extra_headers:
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})
        return

    await send_bytes(
        send,
        status,
        body,
        content_type=b"application/json; charset=utf-8",
        extra_headers=extra_headers,
    )


async def send_html_bytes(
    send: Send,
    status: int,
    body: bytes,
    *,
    extra_headers: ASGIHeaders = (),
) -> None:
    """Send an HTML ASGI response from pre-encoded UTF-8 bytes."""
    if not extra_headers:
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"text/html; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})
        return

    await send_bytes(
        send,
        status,
        body,
        content_type=b"text/html; charset=utf-8",
        extra_headers=extra_headers,
    )


async def send_text(
    send: Send,
    status: int,
    text: str,
    *,
    extra_headers: ASGIHeaders = (),
) -> None:
    """Send a UTF-8 plain-text ASGI response."""
    await send_bytes(
        send,
        status,
        text.encode("utf-8"),
        content_type=b"text/plain; charset=utf-8",
        extra_headers=extra_headers,
    )
