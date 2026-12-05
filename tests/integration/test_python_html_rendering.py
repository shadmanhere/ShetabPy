"""Integration tests for Phase 1 multi-mode rendering, Python HTML, errors, and AOT."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from shetabpy import (
    GET,
    HTML,
    AuthBackend,
    AuthIdentity,
    Controller,
    CORSConfig,
    HTTPException,
    Inject,
    RedirectResponse,
    RenderingConfig,
    RenderMode,
    Request,
    SafeHTML,
    Scope,
    SecurityHeadersConfig,
    Service,
    Shetab,
    ShetabConfig,
    StreamingHTMLResponse,
    auth_middleware,
    html_format,
    require_auth,
    safe_html,
    send_html_bytes,
)
from shetabpy.cli.main import main
from shetabpy.core.asgi import HTTPScope, Receive, Send
from shetabpy.core.compiler import build_compiled_artifacts, build_registry
from shetabpy.exceptions import ConfigurationError


@Service(scope=Scope.APPLICATION)
class _GreetingService:
    def title(self) -> str:
        return "ShetabPy Portal"


class _HeaderAuthBackend(AuthBackend):
    async def authenticate(self, request: Request) -> AuthIdentity | None:
        token = request.headers.get("authorization")
        if token == "Bearer secret":
            return AuthIdentity(subject="alice", scopes=frozenset({"dashboard:read"}))
        return None


async def test_mixed_python_html_and_json_routes_share_infrastructure() -> None:
    @Controller("/")
    class WebController:
        def __init__(self, svc: Inject[_GreetingService]) -> None:
            self.svc = svc

        @GET("/", render="python")
        async def home(self, user: str = "<guest>") -> SafeHTML:
            return html_format(
                "<h1>{title}</h1><p>Hello {user}</p>",
                title=self.svc.title(),
                user=user,
            )

        @GET("/sync-page", render="python")
        def sync_page(self) -> HTML:
            resp = HTML("<h2>Sync HTML</h2>", status_code=201, headers={"X-Page": "sync"})
            resp.set_cookie("visited", "1", httponly=True, secure=True)
            return resp

        @GET("/stream", render="python")
        async def stream_page(self) -> StreamingHTMLResponse:
            def chunks() -> Iterator[SafeHTML | str]:
                yield safe_html("<ul>")
                yield "<li>item</li>"
                yield safe_html("</ul>")

            return StreamingHTMLResponse(chunks())

        @GET("/protected", render="python")
        async def protected(self) -> HTML:
            identity = require_auth(("dashboard:read",))
            return HTML(html_format("<p>Welcome {sub}</p>", sub=identity.subject))

        @GET("/go", render="python")
        async def go(self, to_home: bool = False) -> HTML | RedirectResponse:
            if to_home:
                return RedirectResponse("/")
            return HTML("<p>Stay</p>")

    @GET("/api/status")
    async def api_status() -> dict[str, str]:
        return {"status": "ok"}

    @GET("/api/protected")
    async def api_protected() -> dict[str, str]:
        identity = require_auth(("dashboard:read",))
        return {"user": identity.subject}

    app = Shetab(
        controllers=[WebController],
        routes=[api_status, api_protected],
        services=[_GreetingService],
        middlewares=[auth_middleware(_HeaderAuthBackend())],
        cors=CORSConfig(allow_origins=("https://example.com",)),
        security_headers=SecurityHeadersConfig(),
        auto_discover=False,
    )

    transport = httpx.ASGITransport(app=app)
    async with app, httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_home = await client.get("/?user=<script>alert(1)</script>")
        assert r_home.status_code == 200
        assert r_home.headers["content-type"].startswith("text/html")
        assert r_home.headers["x-content-type-options"] == "nosniff"
        assert "<h1>ShetabPy Portal</h1>" in r_home.text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in r_home.text
        assert "<script>alert(1)</script>" not in r_home.text

        r_sync = await client.get("/sync-page")
        assert r_sync.status_code == 201
        assert r_sync.headers["x-page"] == "sync"
        assert "visited=1" in r_sync.headers["set-cookie"]
        assert r_sync.text == "<h2>Sync HTML</h2>"

        r_stream = await client.get("/stream")
        assert r_stream.status_code == 200
        assert r_stream.headers["content-type"].startswith("text/html")
        assert r_stream.text == "<ul><li>item</li></ul>"

        r_redirect = await client.get("/go?to_home=true", follow_redirects=False)
        assert r_redirect.status_code == 307
        assert r_redirect.headers["location"] == "/"

        r_api = await client.get("/api/status")
        assert r_api.status_code == 200
        assert r_api.json() == {"status": "ok"}

        # HTML route returns HTML 401; JSON route returns JSON 401.
        r_html_unauth = await client.get("/protected")
        assert r_html_unauth.status_code == 401
        assert r_html_unauth.headers["content-type"].startswith("text/html")
        assert r_html_unauth.headers["x-frame-options"] == "DENY"
        assert "401" in r_html_unauth.text
        assert "Authentication required." in r_html_unauth.text

        r_api_unauth = await client.get("/api/protected")
        assert r_api_unauth.status_code == 401
        assert r_api_unauth.headers["content-type"].startswith("application/json")
        assert r_api_unauth.json()["error"]["code"] == "unauthorized"

        r_html_auth = await client.get(
            "/protected",
            headers={"Authorization": "Bearer secret"},
        )
        assert r_html_auth.status_code == 200
        assert r_html_auth.text == "<p>Welcome alice</p>"


async def test_html_error_pages_and_raw_str_render_error() -> None:
    @GET("/items/{item_id}", render="python")
    async def item_page(item_id: int) -> HTML:
        if item_id == 0:
            raise HTTPException(404, "Item <0> missing", error_code="item_missing")
        if item_id < 0:
            raise RuntimeError("boom <secret>")
        return HTML(html_format("<p>Item {id}</p>", id=item_id))

    @GET("/unsafe-return", render="python")
    async def unsafe_return() -> object:
        return "<h1>Raw string must not pass</h1>"

    prod_app = Shetab(
        config=ShetabConfig(environment="production", debug=True),
        routes=[item_page, unsafe_return],
        security_headers=SecurityHeadersConfig(),
        auto_discover=False,
    )
    dev_app = Shetab(
        config=ShetabConfig(environment="development", debug=True),
        routes=[item_page],
        auto_discover=False,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=prod_app),
        base_url="http://testserver",
    ) as client:
        # Path param 422 on rendered route returns HTML error page
        r_422 = await client.get("/items/not-an-int")
        assert r_422.status_code == 422
        assert r_422.headers["content-type"].startswith("text/html")
        assert r_422.headers["x-content-type-options"] == "nosniff"
        assert "validation_error" in r_422.text

        r_404 = await client.get("/items/0")
        assert r_404.status_code == 404
        assert r_404.headers["content-type"].startswith("text/html")
        assert "Item &lt;0&gt; missing" in r_404.text

        r_500 = await client.get("/items/-1")
        assert r_500.status_code == 500
        assert r_500.headers["content-type"].startswith("text/html")
        assert "RuntimeError" not in r_500.text

        r_unsafe = await client.get("/unsafe-return")
        assert r_unsafe.status_code == 500
        assert r_unsafe.headers["content-type"].startswith("text/html")
        assert "Raw string must not pass" not in r_unsafe.text

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=dev_app),
        base_url="http://testserver",
    ) as dev_client:
        r_dev_500 = await dev_client.get("/items/-1")
        assert r_dev_500.status_code == 500
        assert r_dev_500.headers["content-type"].startswith("text/html")
        assert "RuntimeError: boom &lt;secret&gt;" in r_dev_500.text


async def test_default_render_mode_and_custom_engine_extensibility() -> None:
    class MockTemplateEngine:
        mode: RenderMode = "template"

        async def render(
            self,
            value: object,
            *,
            scope: HTTPScope,
            receive: Receive,
            send: Send,
            status_code: int,
        ) -> None:
            del scope, receive
            await send_html_bytes(send, status_code, f"<tpl>{value}</tpl>".encode())

    @GET("/default-html")
    async def default_html() -> HTML:
        return HTML("<p>Default</p>")

    @GET("/api/data", render="json")
    async def api_data() -> dict[str, int]:
        return {"value": 1}

    @GET("/api/fail", render="json")
    async def api_fail() -> dict[str, int]:
        raise HTTPException(400, "bad input", error_code="bad_input")

    @GET("/tpl", render="template")
    async def tpl_route() -> object:
        return "ok"

    app = Shetab(
        routes=[default_html, api_data, api_fail],
        rendering=RenderingConfig(default_mode="python"),
        auto_discover=False,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        r_html = await client.get("/default-html")
        assert r_html.status_code == 200
        assert r_html.text == "<p>Default</p>"

        # Unmatched 404 follows default_mode="python" -> HTML 404
        r_missing = await client.get("/does-not-exist")
        assert r_missing.status_code == 404
        assert r_missing.headers["content-type"].startswith("text/html")

        # Explicit render="json" overrides default_mode="python", including errors
        r_json = await client.get("/api/data")
        assert r_json.status_code == 200
        assert r_json.json() == {"value": 1}

        r_json_err = await client.get("/api/fail")
        assert r_json_err.status_code == 400
        assert r_json_err.headers["content-type"].startswith("application/json")
        assert r_json_err.json()["error"]["code"] == "bad_input"

    # Unregistered mode fails at compile time.
    from shetabpy import RenderRegistry

    @GET("/explicit-py", render="python")
    async def explicit_py() -> HTML:
        return HTML("<p>x</p>")

    with pytest.raises(ConfigurationError, match="No RenderEngine is registered"):
        Shetab(
            routes=[explicit_py],
            render_registry=RenderRegistry(include_defaults=False),
            auto_discover=False,
        )

    # Custom engine plugs in cleanly without modifying core.
    custom_registry = RenderRegistry()
    custom_registry.register("template", MockTemplateEngine())
    tpl_app = Shetab(
        routes=[tpl_route],
        render_registry=custom_registry,
        auto_discover=False,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=tpl_app),
        base_url="http://testserver",
    ) as tpl_client:
        r_tpl = await tpl_client.get("/tpl")
        assert r_tpl.status_code == 200
        assert r_tpl.text == "<tpl>ok</tpl>"


async def test_aot_build_and_cli_routes_for_python_html_rendering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_name = "aot_render_sample"
    pkg = tmp_path / pkg_name
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "app.py").write_text(
        """from __future__ import annotations

from shetabpy import (
    GET,
    HTML,
    Inject,
    SafeHTML,
    Scope,
    SecurityHeadersConfig,
    Service,
    Shetab,
    html_format,
)


@Service(scope=Scope.APPLICATION)
class SiteConfig:
    def title(self) -> str:
        return "AOT Render Site"


@GET("/", render="python")
async def index(site: Inject[SiteConfig], name: str = "World") -> SafeHTML:
    return html_format("<h1>{t}</h1><p>{n}</p>", t=site.title(), n=name)


@GET("/about", render="python")
def about() -> HTML:
    return HTML("<p>About</p>", status_code=200, headers={"X-Mode": "python"})


@GET("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


app = Shetab(security_headers=SecurityHeadersConfig())
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    for name in list(sys.modules):
        if name == pkg_name or name.startswith(f"{pkg_name}."):
            del sys.modules[name]

    rc_routes = main(["routes", "--scan", f"{pkg_name}.app", "--json"])
    assert rc_routes == 0
    routes_json = json.loads(capsys.readouterr().out)
    render_by_path = {entry["path"]: entry["render_mode"] for entry in routes_json}
    assert render_by_path == {"/": "python", "/about": "python", "/api/health": "json"}

    registry = build_registry(scan=[f"{pkg_name}.app"])
    from shetabpy.core.compiler import build_application_bundle

    bundle = build_application_bundle(scan=[f"{pkg_name}.app"])
    result = build_compiled_artifacts(
        bundle.registry,
        output_dir=Path(".shetab"),
        di_graph=bundle.di_graph,
        app_settings=bundle.app_settings,
    )
    assert len(registry.routes) == 3

    compiled_src = result.compiled_app_path.read_text(encoding="utf-8")
    manifest_src = result.manifest_path.read_text(encoding="utf-8")
    abs_path_pattern = re.compile(r"(?:[A-Za-z]:[/\\]|/Users/|/home/)")
    assert not abs_path_pattern.search(compiled_src)
    assert not abs_path_pattern.search(manifest_src)

    manifest = json.loads(manifest_src)
    manifest_modes = {r["path"]: r["render_mode"] for r in manifest["routes"]}
    assert manifest_modes == {"/": "python", "/about": "python", "/api/health": "json"}

    spec = importlib.util.spec_from_file_location(
        "aot_compiled_render_app",
        result.compiled_app_path,
    )
    assert spec is not None and spec.loader is not None
    compiled_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(compiled_mod)
    compiled_app = compiled_mod.app
    assert isinstance(compiled_app, Shetab)

    async with (
        compiled_app,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=compiled_app),
            base_url="http://testserver",
        ) as client,
    ):
        r_index = await client.get("/?name=<b>XSS</b>")
        assert r_index.status_code == 200
        assert r_index.headers["content-type"].startswith("text/html")
        assert r_index.headers["x-content-type-options"] == "nosniff"
        assert r_index.text == "<h1>AOT Render Site</h1><p>&lt;b&gt;XSS&lt;/b&gt;</p>"

        r_about = await client.get("/about")
        assert r_about.status_code == 200
        assert r_about.headers["x-mode"] == "python"
        assert r_about.text == "<p>About</p>"

        r_health = await client.get("/api/health")
        assert r_health.status_code == 200
        assert r_health.json() == {"status": "ok"}
