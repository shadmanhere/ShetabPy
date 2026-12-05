"""Unit tests for CORS, SecurityHeaders, BodySizeLimit, and Auth middleware."""

from __future__ import annotations

import pytest

from shetabpy import (
    AuthIdentity,
    ConfigurationError,
    CORSConfig,
    HTTPException,
    HTTPScope,
    JSONResponse,
    Request,
    SecurityHeadersConfig,
    auth_middleware,
    body_size_limit_middleware,
    cors_middleware,
    get_auth_identity,
    require_auth,
    security_headers_middleware,
)
from shetabpy.core.asgi import ASGIEvent, ASGIHeader, HTTPHandler, Receive, Send


async def _run_middleware_app(
    app_fn: HTTPHandler,
    *,
    method: str = "GET",
    headers: tuple[ASGIHeader, ...] = (),
    body: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    sent: list[dict[str, object]] = []
    sent_body = False

    async def receive() -> ASGIEvent:
        nonlocal sent_body
        if sent_body:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent_body = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(msg: dict[str, object]) -> None:
        sent.append(msg)

    scope: HTTPScope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "path": "/test",
        "query_string": b"",
        "headers": headers,
    }
    from typing import cast

    await app_fn(scope, receive, send)
    status = cast("int", sent[0]["status"])
    raw_headers = cast("list[ASGIHeader]", sent[0]["headers"])
    hdrs = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in raw_headers}
    resp_body = b"".join(
        cast("bytes", m.get("body", b"")) for m in sent[1:] if m.get("type") == "http.response.body"
    )
    return (status, hdrs, resp_body)


def test_cors_config_rejects_wildcard_with_credentials() -> None:
    with pytest.raises(ConfigurationError, match="allow_credentials=True"):
        CORSConfig(allow_origins=("*",), allow_credentials=True)


async def test_cors_preflight_and_actual_response_headers() -> None:
    async def ok_handler(scope: HTTPScope, receive: Receive, send: Send) -> None:
        await JSONResponse({"ok": True})(scope, receive, send)

    cfg = CORSConfig(
        allow_origins=("https://app.example.com",),
        allow_credentials=True,
        expose_headers=("X-Request-Id",),
    )
    wrapped = cors_middleware(cfg)(ok_handler)

    # Preflight allowed
    status, hdrs, _ = await _run_middleware_app(
        wrapped,
        method="OPTIONS",
        headers=(
            (b"origin", b"https://app.example.com"),
            (b"access-control-request-method", b"POST"),
        ),
    )
    assert status == 204
    assert hdrs["access-control-allow-origin"] == "https://app.example.com"
    assert hdrs["access-control-allow-credentials"] == "true"
    assert hdrs["vary"] == "Origin"

    # Preflight disallowed origin
    with pytest.raises(HTTPException) as exc_info:
        await _run_middleware_app(
            wrapped,
            method="OPTIONS",
            headers=(
                (b"origin", b"https://evil.example.com"),
                (b"access-control-request-method", b"GET"),
            ),
        )
    assert exc_info.value.status_code == 403

    # Actual request
    status2, hdrs2, _ = await _run_middleware_app(
        wrapped,
        method="GET",
        headers=((b"origin", b"https://app.example.com"),),
    )
    assert status2 == 200
    assert hdrs2["access-control-allow-origin"] == "https://app.example.com"
    assert hdrs2["access-control-expose-headers"] == "X-Request-Id"


async def test_security_headers_and_body_size_limit_middlewares() -> None:
    async def handler(scope: HTTPScope, receive: Receive, send: Send) -> None:
        req = Request(scope, receive)
        raw = await req.body()
        await JSONResponse({"len": len(raw)}, headers={"X-Frame-Options": "SAMEORIGIN"})(
            scope,
            receive,
            send,
        )

    secured = security_headers_middleware(SecurityHeadersConfig())(
        body_size_limit_middleware(10)(handler)
    )
    status, hdrs, _ = await _run_middleware_app(secured, method="POST", body=b"hello")
    assert status == 200
    assert hdrs["x-content-type-options"] == "nosniff"
    # Existing handler header must not be overwritten.
    assert hdrs["x-frame-options"] == "SAMEORIGIN"
    assert hdrs["referrer-policy"] == "strict-origin-when-cross-origin"

    with pytest.raises(HTTPException) as exc_len:
        await _run_middleware_app(
            secured,
            method="POST",
            headers=((b"content-length", b"100"),),
            body=b"small",
        )
    assert exc_len.value.status_code == 413

    with pytest.raises(HTTPException) as exc_stream:
        await _run_middleware_app(secured, method="POST", body=b"0123456789abcdef")
    assert exc_stream.value.status_code == 413


async def test_auth_middleware_and_require_auth_extension_point() -> None:
    class HeaderTokenBackend:
        async def authenticate(self, request: Request) -> AuthIdentity | None:
            token = request.headers.get("authorization")
            if token == "Bearer admin":
                return AuthIdentity(subject="user-1", scopes=frozenset({"read", "write"}))
            if token == "Bearer reader":
                return AuthIdentity(subject="user-2", scopes=frozenset({"read"}))
            return None

    async def protected(scope: HTTPScope, receive: Receive, send: Send) -> None:
        ident = require_auth(("write",))
        await JSONResponse({"sub": ident.subject})(scope, receive, send)

    wrapped = auth_middleware(HeaderTokenBackend())(protected)

    with pytest.raises(HTTPException) as exc_401:
        await _run_middleware_app(wrapped)
    assert exc_401.value.status_code == 401
    assert exc_401.value.headers == {"WWW-Authenticate": "Bearer"}

    with pytest.raises(HTTPException) as exc_401_custom:
        require_auth(www_authenticate='Basic realm="Ops"')
    assert exc_401_custom.value.status_code == 401
    assert exc_401_custom.value.headers == {"WWW-Authenticate": 'Basic realm="Ops"'}

    with pytest.raises(HTTPException) as exc_403:
        await _run_middleware_app(wrapped, headers=((b"authorization", b"Bearer reader"),))
    assert exc_403.value.status_code == 403

    status, _, body = await _run_middleware_app(
        wrapped, headers=((b"authorization", b"Bearer admin"),)
    )
    assert status == 200
    assert body == b'{"sub":"user-1"}'
    assert get_auth_identity() is None
