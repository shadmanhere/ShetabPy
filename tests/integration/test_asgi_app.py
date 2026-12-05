"""Integration tests for Shetab ASGI application execution via HTTPX."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from shetabpy import (
    HTTPException,
    HTTPScope,
    Shetab,
    ShetabConfig,
    get_request_context,
    send_json_bytes,
)
from shetabpy.core.asgi import Receive, Send


async def test_default_app_returns_structured_404() -> None:
    app = Shetab()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/missing")

    assert response.status_code == 404
    req_id = response.headers["x-request-id"]
    assert req_id
    assert response.json() == {
        "error": {
            "status": 404,
            "message": "Not Found",
            "code": "not_found",
            "request_id": req_id,
        }
    }


async def test_custom_http_handler_and_http_exception_headers() -> None:
    app = Shetab()

    async def handler(scope: HTTPScope, receive: Receive, send: Send) -> None:
        del receive
        if scope["path"] == "/ping":
            payload = json.dumps({"pong": True, "method": scope["method"]}).encode("utf-8")
            await send_json_bytes(send, 200, payload, extra_headers=[(b"x-custom", b"ok")])
            return
        raise HTTPException(
            status_code=401,
            detail="Unauthorized",
            error_code="auth_required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    app.set_http_handler(handler)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        ok_resp = await client.get("/ping")
        err_resp = await client.get("/private")

    assert ok_resp.status_code == 200
    assert ok_resp.headers["x-custom"] == "ok"
    assert ok_resp.json() == {"pong": True, "method": "GET"}

    assert err_resp.status_code == 401
    assert err_resp.headers["www-authenticate"] == "Bearer"
    assert err_resp.json()["error"]["code"] == "auth_required"


async def test_unhandled_exception_returns_safe_500() -> None:
    async def broken_handler(scope: HTTPScope, receive: Receive, send: Send) -> None:
        del scope, receive, send
        raise ValueError("internal secret")

    app = Shetab(
        config=ShetabConfig(environment="production", debug=False),
        http_handler=broken_handler,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/crash")

    assert response.status_code == 500
    req_id = response.headers["x-request-id"]
    assert req_id
    assert response.json() == {
        "error": {
            "status": 500,
            "message": "Internal Server Error",
            "code": "internal_server_error",
            "request_id": req_id,
        }
    }


async def test_async_context_manager_runs_lifecycle_hooks() -> None:
    app = Shetab()
    events: list[str] = []

    @app.on_startup
    async def init_resources() -> None:
        app.state.set("ready", True)
        events.append("started")

    @app.on_shutdown
    async def close_resources() -> None:
        app.state.clear()
        events.append("stopped")

    async with app:
        assert app.state.get_typed("ready", bool) is True
        assert app.lifecycle.state == "running"

    assert app.lifecycle.state == "stopped"
    assert not app.state.contains("ready")
    assert events == ["started", "stopped"]


async def test_unsupported_scope_raises_not_implemented() -> None:
    app = Shetab()

    async def receive() -> dict[str, object]:
        return {}

    async def send(message: dict[str, object]) -> None:
        del message

    with pytest.raises(NotImplementedError, match="websocket"):
        await app({"type": "websocket"}, receive, send)


async def test_concurrent_requests_isolate_request_context() -> None:
    app = Shetab()

    async def handler(scope: HTTPScope, receive: Receive, send: Send) -> None:
        del scope, receive
        await asyncio.sleep(0.01)
        ctx = get_request_context()
        assert ctx is not None
        payload = json.dumps({"request_id": ctx.request_id, "path": ctx.path}).encode("utf-8")
        await send_json_bytes(send, 200, payload)

    app.set_http_handler(handler)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        responses = await asyncio.gather(
            *(
                client.get(f"/items/{idx}", headers={"x-request-id": f"req-{idx}"})
                for idx in range(20)
            )
        )

    for idx, response in enumerate(responses):
        assert response.status_code == 200
        assert response.json() == {"request_id": f"req-{idx}", "path": f"/items/{idx}"}
    assert get_request_context() is None
