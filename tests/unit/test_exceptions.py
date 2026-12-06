"""Unit tests for exception serialization and custom exception handler MRO dispatch."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from io import StringIO
from typing import Annotated, cast
from urllib.error import URLError

import httpx
import pytest
from pydantic import BaseModel

from shetabpy import (
    GET,
    HTML,
    POST,
    ClientDisconnect,
    ConfigurationError,
    CORSConfig,
    ErrorResponse,
    Form,
    HTTPException,
    HTTPScope,
    JSONResponse,
    LifecycleError,
    RenderingConfig,
    Router,
    SecurityHeadersConfig,
    Shetab,
    ShetabConfig,
    StreamingResponse,
    serialize_error,
)
from shetabpy.core.asgi import ASGIEvent, ASGIHeader, Receive, Send, encode_headers, send_json_bytes
from shetabpy.core.compiler import read_request_body
from shetabpy.http.request import Request
from shetabpy.logging import TextLogFormatter
from shetabpy.rendering.images import optimizer as img_optimizer


def test_serialize_error_omits_none_fields() -> None:
    raw = serialize_error(404, "Not Found", code="not_found")
    parsed = json.loads(raw.decode("utf-8"))
    assert parsed == {
        "error": {
            "status": 404,
            "message": "Not Found",
            "code": "not_found",
        }
    }


async def test_custom_exception_handler_uses_mro_resolution() -> None:
    class BaseDomainError(Exception):
        pass

    class SpecificDomainError(BaseDomainError):
        pass

    app = Shetab()

    @app.exception_handler(BaseDomainError)
    async def handle_domain_error(
        scope: HTTPScope,
        exc: BaseDomainError,
        send: Send,
    ) -> None:
        del scope
        payload = serialize_error(422, str(exc), code="domain_error")
        await send_json_bytes(send, 422, payload)

    async def handler(scope: HTTPScope, receive: Receive, send: Send) -> None:
        del scope, receive, send
        raise SpecificDomainError("invalid domain state")

    app.set_http_handler(handler)

    sent: list[dict[str, object]] = []

    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    scope: HTTPScope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": "/domain",
        "query_string": b"",
        "headers": (),
    }
    await app(scope, receive, send)

    assert sent[0]["status"] == 422
    body = sent[1]["body"]
    assert isinstance(body, bytes)
    assert json.loads(body)["error"]["code"] == "domain_error"


async def test_production_masks_internal_exception_details() -> None:
    async def boom_handler(scope: HTTPScope, receive: Receive, send: Send) -> None:
        del scope, receive, send
        raise RuntimeError("database password leaked")

    prod_app = Shetab(
        config=ShetabConfig(environment="production", debug=True),
        http_handler=boom_handler,
    )
    debug_app = Shetab(
        config=ShetabConfig(environment="development", debug=True),
        http_handler=boom_handler,
    )

    async def invoke(target: Shetab) -> ErrorResponse:
        sent: list[dict[str, object]] = []

        async def receive() -> dict[str, object]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, object]) -> None:
            sent.append(message)

        scope: HTTPScope = {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "path": "/boom",
            "query_string": b"",
            "headers": (),
        }
        await target(scope, receive, send)
        body = sent[1]["body"]
        assert isinstance(body, bytes)
        return ErrorResponse.model_validate_json(body)

    prod_payload = await invoke(prod_app)
    debug_payload = await invoke(debug_app)

    assert prod_payload.error.debug_detail is None
    assert debug_payload.error.debug_detail is not None
    assert "database password leaked" in debug_payload.error.debug_detail


def test_http_exception_copies_headers() -> None:
    headers = {"X-Test": "1"}
    exc = HTTPException(400, "Bad Request", headers=headers)
    headers["X-Test"] = "2"
    assert exc.headers == {"X-Test": "1"}


def test_http_exception_and_encode_headers_reject_control_chars() -> None:
    with pytest.raises(ValueError, match="Invalid control character in header value"):
        HTTPException(400, "Bad", headers={"X-Test": "ok\r\nX-Injected: evil"})
    with pytest.raises(ValueError, match="Invalid control character in header name"):
        HTTPException(400, "Bad", headers={"X-Bad\n": "val"})
    with pytest.raises(ValueError, match="Header name must not be empty"):
        HTTPException(400, "Bad", headers={"   ": "val"})

    with pytest.raises(ValueError, match="Invalid control character in header value"):
        encode_headers({"X-Test": "ok\nInjected: 1"})
    with pytest.raises(ValueError, match="Invalid control character in header name"):
        encode_headers({"X-Bad\x00": "1"})
    with pytest.raises(ValueError, match="Header name must not be empty"):
        encode_headers({"": "1"})


@pytest.mark.parametrize("use_middlewares", [False, True])
async def test_streaming_error_after_response_start_does_not_send_second_start(
    use_middlewares: bool,
) -> None:
    @GET("/stream-boom")
    async def stream_boom() -> StreamingResponse:
        async def gen() -> AsyncIterator[bytes]:
            yield b"first-"
            raise RuntimeError("mid-stream failure")

        return StreamingResponse(gen(), media_type="text/plain")

    app = Shetab(
        routes=[stream_boom],
        cors=CORSConfig(allow_origins=("*",)) if use_middlewares else None,
        security_headers=SecurityHeadersConfig() if use_middlewares else None,
        auto_discover=False,
    )
    log_buf = StringIO()
    handler = logging.StreamHandler(log_buf)
    app.logger.addHandler(handler)

    sent: list[dict[str, object]] = []

    async def receive() -> ASGIEvent:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    scope: HTTPScope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": "/stream-boom",
        "query_string": b"",
        "headers": (),
    }
    with pytest.raises(RuntimeError, match="mid-stream failure"):
        await app(scope, receive, send)

    starts = [m for m in sent if m.get("type") == "http.response.start"]
    assert len(starts) == 1
    assert starts[0]["status"] == 200
    assert log_buf.getvalue().count("Exception raised after HTTP response started") == 1


async def test_custom_exception_handler_failure_respects_response_started() -> None:
    app = Shetab(auto_discover=False)

    @app.exception_handler(ValueError)
    async def partial_handler(scope: HTTPScope, exc: ValueError, send: Send) -> None:
        del scope, exc
        await send({"type": "http.response.start", "status": 400, "headers": []})
        raise RuntimeError("handler failed after headers")

    async def boom_handler(scope: HTTPScope, receive: Receive, send: Send) -> None:
        del scope, receive, send
        raise ValueError("trigger")

    app.set_http_handler(boom_handler)

    sent: list[dict[str, object]] = []

    async def receive() -> ASGIEvent:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    scope: HTTPScope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": "/partial",
        "query_string": b"",
        "headers": (),
    }
    with pytest.raises(RuntimeError, match="handler failed after headers"):
        await app(scope, receive, send)

    starts = [m for m in sent if m.get("type") == "http.response.start"]
    assert len(starts) == 1
    assert starts[0]["status"] == 400


async def test_error_boundary_preserves_request_id_and_rejects_unsafe_header() -> None:
    @GET("/fail")
    async def fail_json() -> dict[str, str]:
        raise RuntimeError("boom")

    @GET("/fail-html", render="python")
    async def fail_html() -> HTML:
        raise RuntimeError("boom html")

    app = Shetab(
        routes=[fail_json, fail_html],
        cors=CORSConfig(allow_origins=("https://app.example.com",)),
        security_headers=SecurityHeadersConfig(),
        auto_discover=False,
    )
    log_buf = StringIO()
    log_handler = logging.StreamHandler(log_buf)
    log_handler.setFormatter(TextLogFormatter())
    app.logger.addHandler(log_handler)

    async def run_req(
        path: str,
        *,
        headers: tuple[ASGIHeader, ...] = (),
    ) -> tuple[int, dict[str, str], bytes]:
        sent: list[dict[str, object]] = []

        async def receive() -> ASGIEvent:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, object]) -> None:
            sent.append(message)

        scope: HTTPScope = {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "path": path,
            "query_string": b"",
            "headers": headers,
        }
        await app(scope, receive, send)
        status = cast("int", sent[0]["status"])
        raw_hdrs = cast("list[ASGIHeader]", sent[0]["headers"])
        hdrs = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in raw_hdrs}
        body = cast("bytes", sent[1]["body"])
        return (status, hdrs, body)

    status, hdrs, body = await run_req("/fail")
    assert status == 500
    gen_id = hdrs["x-request-id"]
    assert gen_id and gen_id != "-"
    parsed = ErrorResponse.model_validate_json(body)
    assert parsed.error.request_id == gen_id
    assert f"request_id={gen_id!r}" in log_buf.getvalue()

    status_html, hdrs_html, body_html = await run_req("/fail-html")
    assert status_html == 500
    html_id = hdrs_html["x-request-id"]
    assert html_id in body_html.decode("utf-8")

    # Unsafe CR/LF in incoming X-Request-Id is replaced by a safe generated ID.
    _, hdrs_safe, _ = await run_req("/fail", headers=((b"x-request-id", b"bad\r\nX-Evil: 1"),))
    assert "\r" not in hdrs_safe["x-request-id"]
    assert "\n" not in hdrs_safe["x-request-id"]


async def test_5xx_http_exception_is_logged_and_remote_fetch_does_not_leak_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_urlopen(*_args: object, **_kwargs: object) -> object:
        raise URLError("[Errno 111] Connection refused to 10.0.0.5:8080")

    monkeypatch.setattr(img_optimizer, "urlopen", failing_urlopen)
    with pytest.raises(HTTPException) as fetch_err:
        img_optimizer._fetch_remote_image_bytes(  # pyright: ignore[reportPrivateUsage]
            "https://cdn.example.com/pic.png",
            max_bytes=1024,
        )
    assert fetch_err.value.status_code == 502
    assert fetch_err.value.detail == "Failed to fetch remote image."
    assert "10.0.0.5" not in fetch_err.value.detail
    assert isinstance(fetch_err.value.__cause__, URLError)

    @GET("/upstream")
    async def upstream() -> dict[str, str]:
        raise fetch_err.value

    app = Shetab(routes=[upstream], auto_discover=False)
    log_buf = StringIO()
    log_handler = logging.StreamHandler(log_buf)
    log_handler.setFormatter(TextLogFormatter())
    app.logger.addHandler(log_handler)

    sent: list[dict[str, object]] = []

    async def receive() -> ASGIEvent:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    scope: HTTPScope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": "/upstream",
        "query_string": b"",
        "headers": ((b"x-request-id", b"req-502-check"),),
    }
    await app(scope, receive, send)
    assert sent[0]["status"] == 502
    log_text = log_buf.getvalue()
    assert "HTTP 502 exception during HTTP request" in log_text
    assert "req-502-check" in log_text
    assert "10.0.0.5" in log_text


async def test_client_disconnect_raises_and_aborts_gracefully() -> None:
    events_req: list[ASGIEvent] = [
        {"type": "http.request", "body": b'{"partial":', "more_body": True},
        {"type": "http.disconnect"},
    ]

    async def disconnect_receive() -> ASGIEvent:
        return events_req.pop(0)

    req = Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "path": "/upload",
            "query_string": b"",
            "headers": (),
        },
        disconnect_receive,
    )
    with pytest.raises(ClientDisconnect):
        await req.body()

    events_compiler: list[ASGIEvent] = [
        {"type": "http.request", "body": b"half", "more_body": True},
        {"type": "http.disconnect"},
    ]

    async def disconnect_receive_2() -> ASGIEvent:
        return events_compiler.pop(0)

    with pytest.raises(ClientDisconnect):
        await read_request_body(disconnect_receive_2)

    async def app_handler(scope: HTTPScope, receive: Receive, send: Send) -> None:
        del scope, send
        await Request(
            {
                "type": "http",
                "http_version": "1.1",
                "method": "POST",
                "path": "/upload",
                "query_string": b"",
                "headers": (),
            },
            receive,
        ).body()

    app = Shetab(http_handler=app_handler, auto_discover=False)
    log_buf = StringIO()
    app.logger.addHandler(logging.StreamHandler(log_buf))
    sent: list[dict[str, object]] = []
    app_events: list[ASGIEvent] = [
        {"type": "http.request", "body": b"abc", "more_body": True},
        {"type": "http.disconnect"},
    ]

    async def app_receive() -> ASGIEvent:
        return app_events.pop(0)

    async def app_send(message: dict[str, object]) -> None:
        sent.append(message)

    await app(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "path": "/upload",
            "query_string": b"",
            "headers": (),
        },
        app_receive,
        app_send,
    )
    assert sent == []
    assert "Client disconnected during HTTP request" in log_buf.getvalue()


class _ValidationUserPayload(BaseModel):
    name: str
    age: int


class _ValidationLoginForm(BaseModel):
    username: str
    remember: bool


async def test_multi_field_validation_errors_and_malformed_json_400() -> None:
    @POST("/users")
    async def create_user(payload: _ValidationUserPayload) -> dict[str, object]:
        return {"name": payload.name, "age": payload.age}

    @POST("/login")
    async def login(form: Annotated[_ValidationLoginForm, Form()]) -> dict[str, object]:
        return {"username": form.username, "remember": form.remember}

    app = Shetab(routes=[create_user, login], auto_discover=False)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_multi = await client.post("/users", json={"age": "not-an-int"})
        r_bad_json = await client.post(
            "/users",
            content=b'{"name": ',
            headers={"Content-Type": "application/json"},
        )
        r_form_multi = await client.post(
            "/login",
            data={"remember": "not-a-bool"},
        )

    assert r_multi.status_code == 422
    multi_err = ErrorResponse.model_validate(r_multi.json()).error
    assert multi_err.code == "validation_error"
    assert multi_err.errors is not None
    locs = {err.loc for err in multi_err.errors}
    assert ("body", "name") in locs
    assert ("body", "age") in locs

    assert r_bad_json.status_code == 400
    bad_json_err = ErrorResponse.model_validate(r_bad_json.json()).error
    assert bad_json_err.code == "invalid_json"
    assert bad_json_err.errors is None

    assert r_form_multi.status_code == 422
    form_err = ErrorResponse.model_validate(r_form_multi.json()).error
    assert form_err.code == "validation_error"
    assert form_err.errors is not None
    form_locs = {err.loc for err in form_err.errors}
    assert ("form", "username") in form_locs
    assert ("form", "remember") in form_locs


async def test_request_json_and_text_return_400_on_syntax_or_encoding_errors() -> None:
    async def empty_receive() -> ASGIEvent:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def bad_json_receive() -> ASGIEvent:
        return {"type": "http.request", "body": b"{bad", "more_body": False}

    async def bad_utf8_receive() -> ASGIEvent:
        return {"type": "http.request", "body": b"\xff\xfe", "more_body": False}

    scope: HTTPScope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "path": "/raw",
        "query_string": b"",
        "headers": (),
    }

    with pytest.raises(HTTPException) as empty_exc:
        await Request(scope, empty_receive).json()
    assert empty_exc.value.status_code == 400
    assert empty_exc.value.error_code == "invalid_json"

    with pytest.raises(HTTPException) as bad_json_exc:
        await Request(scope, bad_json_receive).json()
    assert bad_json_exc.value.status_code == 400
    assert bad_json_exc.value.error_code == "invalid_json"
    assert bad_json_exc.value.detail == "Invalid JSON request body."

    with pytest.raises(HTTPException) as bad_utf8_exc:
        await Request(scope, bad_utf8_receive).text()
    assert bad_utf8_exc.value.status_code == 400
    assert bad_utf8_exc.value.error_code == "invalid_encoding"


async def test_head_error_responses_omit_body_and_cors_403_has_security_headers() -> None:
    @GET("/items")
    async def list_items() -> dict[str, bool]:
        return {"ok": True}

    @GET("/crash")
    async def crash() -> dict[str, bool]:
        raise RuntimeError("boom")

    app = Shetab(
        routes=[list_items, crash],
        cors=CORSConfig(allow_origins=("https://allowed.example.com",)),
        security_headers=SecurityHeadersConfig(),
        auto_discover=False,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_404 = await client.head("/missing")
        r_405 = await client.head("/items")
        r_500 = await client.head("/crash")
        r_cors_403 = await client.options(
            "/items",
            headers={
                "Origin": "https://evil.example.com",
                "Access-Control-Request-Method": "GET",
            },
        )

    assert r_404.status_code == 404
    assert r_404.content == b""
    assert int(r_404.headers["content-length"]) > 0
    assert r_404.headers["x-request-id"]

    # GET routes automatically support HEAD.
    assert r_405.status_code == 200
    assert r_405.content == b""

    assert r_500.status_code == 500
    assert r_500.content == b""
    assert int(r_500.headers["content-length"]) > 0

    assert r_cors_403.status_code == 403
    assert r_cors_403.headers["x-content-type-options"] == "nosniff"
    assert r_cors_403.headers["x-frame-options"] == "DENY"
    assert r_cors_403.headers["x-request-id"]


async def test_head_405_omits_body() -> None:
    @POST("/only-post")
    async def only_post() -> dict[str, bool]:
        return {"ok": True}

    app = Shetab(routes=[only_post], auto_discover=False)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_405 = await client.head("/only-post")

    assert r_405.status_code == 405
    assert r_405.headers["allow"] == "POST"
    assert r_405.content == b""
    assert int(r_405.headers["content-length"]) > 0


async def test_error_response_negotiates_accept_header_with_render_mode_fallback() -> None:
    @GET("/page", render="python")
    async def page() -> HTML:
        return HTML("<p>ok</p>")

    html_app = Shetab(
        routes=[page],
        rendering=RenderingConfig(default_mode="python"),
        auto_discover=False,
    )
    json_app = Shetab(
        routes=[page],
        rendering=RenderingConfig(default_mode="json"),
        auto_discover=False,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=html_app),
        base_url="http://testserver",
    ) as html_client:
        r_json_pref = await html_client.get(
            "/api/missing",
            headers={"Accept": "application/json"},
        )
        r_wildcard = await html_client.get(
            "/missing",
            headers={"Accept": "*/*"},
        )
        r_q_pref = await html_client.get(
            "/missing",
            headers={"Accept": "text/html;q=0.5, application/json;q=0.9"},
        )

    assert r_json_pref.status_code == 404
    assert r_json_pref.headers["content-type"].startswith("application/json")
    assert r_wildcard.status_code == 404
    assert r_wildcard.headers["content-type"].startswith("text/html")
    assert r_q_pref.status_code == 404
    assert r_q_pref.headers["content-type"].startswith("application/json")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=json_app),
        base_url="http://testserver",
    ) as json_client:
        r_browser = await json_client.get(
            "/missing",
            headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
        )
        r_default_wildcard = await json_client.get(
            "/missing",
            headers={"Accept": "*/*"},
        )

    assert r_browser.status_code == 404
    assert r_browser.headers["content-type"].startswith("text/html")
    assert r_default_wildcard.status_code == 404
    assert r_default_wildcard.headers["content-type"].startswith("application/json")


async def test_high_level_and_status_code_exception_handlers() -> None:
    class PaymentRequiredError(Exception):
        pass

    @GET("/pay")
    async def pay() -> dict[str, str]:
        raise PaymentRequiredError("card expired")

    @GET("/sync-err")
    async def sync_err() -> dict[str, str]:
        raise KeyError("missing_key")

    @GET("/boom")
    async def boom() -> dict[str, str]:
        raise RuntimeError("secret crash")

    app = Shetab(routes=[pay, sync_err, boom], auto_discover=False)

    @app.exception_handler(PaymentRequiredError)
    async def handle_payment(request: Request, exc: PaymentRequiredError) -> JSONResponse:
        return JSONResponse(
            {"path": request.path, "reason": str(exc)},
            status_code=402,
        )

    @app.exception_handler(KeyError)
    def handle_key(request: Request, exc: KeyError) -> HTML:
        return HTML(f"<p>{request.path}:{exc.args[0]}</p>", status_code=400)

    @app.exception_handler(404)
    async def handle_404(request: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse(
            {"custom_404": request.path, "detail": exc.detail},
            status_code=404,
        )

    @app.exception_handler(500)
    async def handle_500(request: Request, exc: Exception) -> JSONResponse:
        del exc
        return JSONResponse({"custom_500": request.path}, status_code=500)

    log_buf = StringIO()
    log_handler = logging.StreamHandler(log_buf)
    log_handler.setFormatter(TextLogFormatter())
    app.logger.addHandler(log_handler)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_402 = await client.get("/pay")
        r_sync = await client.get("/sync-err")
        r_404 = await client.get("/nope")
        r_500 = await client.get("/boom")

    assert r_402.status_code == 402
    assert r_402.json() == {"path": "/pay", "reason": "card expired"}

    assert r_sync.status_code == 400
    assert r_sync.text == "<p>/sync-err:missing_key</p>"

    assert r_404.status_code == 404
    assert r_404.json() == {"custom_404": "/nope", "detail": "Not Found"}

    assert r_500.status_code == 500
    assert r_500.json() == {"custom_500": "/boom"}
    # Unhandled 500 is still logged before invoking custom 500 handler.
    assert "Unhandled exception during HTTP request" in log_buf.getvalue()

    # Failing custom 500 handler falls back to built-in 500 response safely.
    crash_app = Shetab(routes=[boom], auto_discover=False)

    @crash_app.exception_handler(500)
    async def broken_500(request: Request, exc: Exception) -> JSONResponse:
        del request, exc
        raise ValueError("500 handler crashed")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=crash_app),
        base_url="http://testserver",
    ) as crash_client:
        r_fallback = await crash_client.get("/boom")
    assert r_fallback.status_code == 500
    assert r_fallback.json()["error"]["code"] == "internal_server_error"


async def test_exception_group_unwrapping_in_request_dispatch() -> None:
    class DomainError(Exception):
        pass

    @GET("/tg-404")
    async def tg_404() -> dict[str, str]:
        async with asyncio.TaskGroup() as tg:

            async def fail() -> None:
                raise HTTPException(404, "Missing item", error_code="item_missing")

            tg.create_task(fail())
        return {}

    @GET("/tg-domain")
    async def tg_domain() -> dict[str, str]:
        async with asyncio.TaskGroup() as tg:

            async def fail() -> None:
                raise DomainError("bad state")

            tg.create_task(fail())
        return {}

    @GET("/tg-mixed")
    async def tg_mixed() -> dict[str, str]:
        async with asyncio.TaskGroup() as tg:

            async def fail_404() -> None:
                raise HTTPException(404, "Not found")

            async def fail_500() -> None:
                raise RuntimeError("boom inside taskgroup")

            tg.create_task(fail_404())
            tg.create_task(fail_500())
        return {}

    @GET("/tg-disconnect")
    async def tg_disconnect() -> dict[str, str]:
        async with asyncio.TaskGroup() as tg:

            async def fail() -> None:
                raise ClientDisconnect("gone")

            tg.create_task(fail())
        return {}

    app = Shetab(routes=[tg_404, tg_domain, tg_mixed, tg_disconnect], auto_discover=False)

    @app.exception_handler(DomainError)
    async def handle_domain(request: Request, exc: DomainError) -> JSONResponse:
        del request
        return JSONResponse({"domain": str(exc)}, status_code=422)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_404 = await client.get("/tg-404")
        r_domain = await client.get("/tg-domain")
        r_mixed = await client.get("/tg-mixed")

    assert r_404.status_code == 404
    assert r_404.json()["error"]["code"] == "item_missing"
    assert r_domain.status_code == 422
    assert r_domain.json() == {"domain": "bad state"}
    assert r_mixed.status_code == 500
    assert r_mixed.json()["error"]["code"] == "internal_server_error"

    sent: list[dict[str, object]] = []

    async def receive() -> ASGIEvent:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    await app(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "path": "/tg-disconnect",
            "query_string": b"",
            "headers": (),
        },
        receive,
        send,
    )
    assert sent == []


async def test_runtime_mutation_guards_raise_lifecycle_or_configuration_error() -> None:
    app = Shetab(auto_discover=False)

    with pytest.raises(ConfigurationError):
        app.exception_handler(999)

    async with app:
        with pytest.raises(LifecycleError):
            app.add_middleware(lambda nxt: nxt)
        with pytest.raises(LifecycleError):
            app.mount_static("/static", "public")
        with pytest.raises(LifecycleError):
            app.add_service(object)
        with pytest.raises(LifecycleError):
            app.add_provider(lambda: None)
        with pytest.raises(LifecycleError):
            app.add_route(lambda: None)
        with pytest.raises(LifecycleError):
            app.include_router(Router())
        with pytest.raises(LifecycleError):
            app.exception_handler(404)
