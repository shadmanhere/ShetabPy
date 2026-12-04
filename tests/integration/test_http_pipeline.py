"""Integration tests for Phase 4 HTTP bindings, middleware pipeline, security, and AOT."""

from __future__ import annotations

import importlib.util
import re
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated

import httpx
import pytest
from pydantic import BaseModel

from shetabpy import (
    GET,
    POST,
    Cookie,
    CORSConfig,
    Form,
    Header,
    HTTPHandler,
    HTTPScope,
    JSONResponse,
    RedirectResponse,
    Request,
    SecurityHeadersConfig,
    Shetab,
    ShetabConfig,
    StreamingResponse,
)
from shetabpy.core.asgi import Receive, Send
from shetabpy.core.compiler import build_application_components, build_compiled_artifacts


class LoginPayload(BaseModel):
    username: str
    remember: bool = False


@GET("/headers-cookies")
async def read_headers_and_cookies(
    request: Request,
    x_req_tag: Annotated[str, Header()],
    session_id: Annotated[str | None, Cookie()] = None,
) -> dict[str, object]:
    return {
        "method": request.method,
        "tag": x_req_tag,
        "session_id": session_id,
    }


@POST("/login")
async def login_form(data: Annotated[LoginPayload, Form()]) -> JSONResponse:
    resp = JSONResponse({"user": data.username, "remember": data.remember}, status_code=200)
    resp.set_cookie("session_id", f"tok-{data.username}")
    return resp


@GET("/redirect")
async def go_redirect() -> RedirectResponse:
    return RedirectResponse("/headers-cookies", status_code=302)


@GET("/stream")
async def stream_chunks() -> StreamingResponse:
    async def gen() -> AsyncIterator[bytes]:
        yield b"part1-"
        yield b"part2"

    return StreamingResponse(gen(), media_type="text/plain; charset=utf-8")


async def test_middleware_order_cors_security_and_http_bindings() -> None:
    order: list[str] = []

    def make_tracer(name: str) -> object:
        def middleware(next_handler: HTTPHandler) -> HTTPHandler:
            async def call(scope: HTTPScope, receive: Receive, send: Send) -> None:
                order.append(f"{name}:in")
                await next_handler(scope, receive, send)
                order.append(f"{name}:out")

            return call

        return middleware

    app = Shetab(
        config=ShetabConfig(max_request_body_bytes=1024),
        routes=[read_headers_and_cookies, login_form, go_redirect, stream_chunks],
        cors=CORSConfig(allow_origins=("https://frontend.example.com",)),
        security_headers=SecurityHeadersConfig(),
        auto_discover=False,
    )
    app.add_middleware(make_tracer("outer"))  # type: ignore[arg-type]
    app.add_middleware(make_tracer("inner"))  # type: ignore[arg-type]

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        follow_redirects=False,
    ) as client:
        r_hc = await client.get(
            "/headers-cookies",
            headers={
                "Origin": "https://frontend.example.com",
                "X-Req-Tag": "v1",
                "Cookie": "session_id=abc",
            },
        )
        r_missing_hdr = await client.get(
            "/headers-cookies",
            headers={"Origin": "https://frontend.example.com"},
        )
        r_form = await client.post(
            "/login",
            data={"username": "alice", "remember": "true"},
        )
        r_redir = await client.get("/redirect")
        r_stream = await client.get("/stream")

    assert order[:4] == ["outer:in", "inner:in", "inner:out", "outer:out"]

    assert r_hc.status_code == 200
    assert r_hc.json() == {"method": "GET", "tag": "v1", "session_id": "abc"}
    assert r_hc.headers["access-control-allow-origin"] == "https://frontend.example.com"
    assert r_hc.headers["x-content-type-options"] == "nosniff"
    assert r_hc.headers["x-frame-options"] == "DENY"

    # Error responses (422) still include CORS and Security headers.
    assert r_missing_hdr.status_code == 422
    assert r_missing_hdr.headers["access-control-allow-origin"] == "https://frontend.example.com"
    assert r_missing_hdr.headers["x-content-type-options"] == "nosniff"

    assert r_form.status_code == 200
    assert r_form.json() == {"user": "alice", "remember": True}
    assert "session_id=tok-alice" in r_form.headers["set-cookie"]

    assert r_redir.status_code == 302
    assert r_redir.headers["location"] == "/headers-cookies"

    assert r_stream.status_code == 200
    assert r_stream.text == "part1-part2"


async def test_aot_build_with_http_bindings_and_responses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_name = "aot_http_pkg"
    pkg_dir = tmp_path / pkg_name
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "app_mod.py").write_text(
        """from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated

from pydantic import BaseModel

from shetabpy import GET, POST, Cookie, Form, Header, RedirectResponse, Request, StreamingResponse


class FormIn(BaseModel):
    name: str


@GET("/echo")
async def echo(
    request: Request,
    x_api: Annotated[str, Header()],
    sid: Annotated[str | None, Cookie()] = None,
) -> dict[str, object]:
    return {"path": request.path, "api": x_api, "sid": sid}


@POST("/submit")
async def submit(payload: Annotated[FormIn, Form()]) -> dict[str, str]:
    return {"hello": payload.name}


@GET("/jump")
async def jump() -> RedirectResponse:
    return RedirectResponse("/echo", status_code=302)


@GET("/chunks")
async def chunks() -> StreamingResponse:
    async def gen() -> AsyncIterator[bytes]:
        yield b"a"
        yield b"b"

    return StreamingResponse(gen(), media_type="text/plain")
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    for name in list(sys.modules):
        if name == pkg_name or name.startswith(f"{pkg_name}."):
            del sys.modules[name]

    registry, di_graph = build_application_components(scan=[pkg_name])
    build_res = build_compiled_artifacts(registry, output_dir=Path(".shetab"), di_graph=di_graph)

    compiled_text = build_res.compiled_app_path.read_text(encoding="utf-8")
    assert not re.search(r"(?:[A-Za-z]:[/\\]|/Users/|/home/)", compiled_text)

    spec = importlib.util.spec_from_file_location("gen_http_app", build_res.compiled_app_path)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    compiled_app = mod.create_compiled_app()
    assert isinstance(compiled_app, Shetab)

    transport = httpx.ASGITransport(app=compiled_app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        follow_redirects=False,
    ) as client:
        r_echo = await client.get("/echo", headers={"X-Api": "k1", "Cookie": "sid=c9"})
        r_sub = await client.post("/submit", data={"name": "Ada"})
        r_jump = await client.get("/jump")
        r_chunks = await client.get("/chunks")

    assert r_echo.status_code == 200
    assert r_echo.json() == {"path": "/echo", "api": "k1", "sid": "c9"}
    assert r_sub.status_code == 200
    assert r_sub.json() == {"hello": "Ada"}
    assert r_jump.status_code == 302
    assert r_jump.headers["location"] == "/echo"
    assert r_chunks.status_code == 200
    assert r_chunks.text == "ab"


async def test_aot_build_preserves_app_cors_security_headers_and_middlewares(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shetabpy.core.compiler import build_application_bundle

    pkg_name = "aot_sec_preserved_pkg"
    pkg_dir = tmp_path / pkg_name
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "app_mod.py").write_text(
        """from __future__ import annotations

from shetabpy import (
    GET,
    CORSConfig,
    HTTPScope,
    MutableHeaders,
    SecurityHeadersConfig,
    Shetab,
    ShutdownController,
)
from shetabpy.core.asgi import HTTPHandler, Receive, Send


def tag_header_middleware(next_handler: HTTPHandler) -> HTTPHandler:
    async def wrapped(scope: HTTPScope, receive: Receive, send: Send) -> None:
        async def send_tagged(message: dict[str, object]) -> None:
            if message.get("type") == "http.response.start":
                hdrs = MutableHeaders(message.get("headers", []))  # type: ignore[arg-type]
                hdrs.set("x-custom-mw", "active")
                message = {**message, "headers": hdrs.to_asgi()}
            await send(message)

        await next_handler(scope, receive, send_tagged)

    return wrapped


shutdown_ctrl = ShutdownController()


@GET("/ping")
async def ping() -> dict[str, bool]:
    return {"ok": True}


app = Shetab(
    cors=CORSConfig(allow_origins=("https://ui.example.com",), allow_credentials=True),
    security_headers=SecurityHeadersConfig(x_frame_options="SAMEORIGIN"),
    middlewares=[tag_header_middleware, shutdown_ctrl.middleware()],
    auto_discover=False,
    routes=[ping],
)
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    for name in list(sys.modules):
        if name == pkg_name or name.startswith(f"{pkg_name}."):
            del sys.modules[name]

    bundle = build_application_bundle(scan=[pkg_name])
    assert bundle.app_settings is not None
    assert bundle.app_settings.cors is not None
    assert bundle.app_settings.security_headers is not None
    assert len(bundle.app_settings.middlewares) == 2

    build_res = build_compiled_artifacts(
        bundle.registry,
        output_dir=Path(".shetab"),
        di_graph=bundle.di_graph,
        app_settings=bundle.app_settings,
    )
    compiled_text = build_res.compiled_app_path.read_text(encoding="utf-8")
    assert "_DEFAULT_CORS = CORSConfig(" in compiled_text
    assert "_DEFAULT_SECURITY_HEADERS = SecurityHeadersConfig(" in compiled_text
    assert "_DEFAULT_MIDDLEWARES" in compiled_text

    spec = importlib.util.spec_from_file_location("gen_sec_app", build_res.compiled_app_path)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    compiled_app = mod.create_compiled_app()
    assert isinstance(compiled_app, Shetab)

    async with compiled_app:
        transport = httpx.ASGITransport(app=compiled_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            res = await client.get("/ping", headers={"Origin": "https://ui.example.com"})

    assert res.status_code == 200
    assert res.json() == {"ok": True}
    assert res.headers["access-control-allow-origin"] == "https://ui.example.com"
    assert res.headers["access-control-allow-credentials"] == "true"
    assert res.headers["x-frame-options"] == "SAMEORIGIN"
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["x-custom-mw"] == "active"
