"""Integration tests for Jinja2 templates, shared DI/security, watcher, and AOT builds."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import httpx
import pytest

from shetabpy import (
    GET,
    HTML,
    AuthBackend,
    AuthIdentity,
    Controller,
    Inject,
    Request,
    Scope,
    SecurityHeadersConfig,
    Service,
    Shetab,
    ShetabConfig,
    Template,
    TemplateConfig,
    auth_middleware,
    require_auth,
)
from shetabpy.cli.main import main
from shetabpy.cli.watcher import DevBuildWatcher
from shetabpy.core.compiler import build_application_bundle, build_compiled_artifacts
from shetabpy.rendering.templates import TEMPLATE_EXTENSIONS


@Service(scope=Scope.APPLICATION)
class _BrandService:
    def name(self) -> str:
        return "ShetabWeb"


class _TokenAuth(AuthBackend):
    async def authenticate(self, request: Request) -> AuthIdentity | None:
        if request.headers.get("authorization") == "Bearer tpl-token":
            return AuthIdentity(subject="bob", scopes=frozenset({"pages:read"}))
        return None


async def test_template_routes_share_di_auth_security_and_html_errors(tmp_path: Path) -> None:
    tpl_dir = tmp_path / "templates"
    (tpl_dir / "layouts").mkdir(parents=True)
    (tpl_dir / "pages").mkdir(parents=True)
    (tpl_dir / "layouts" / "base.html").write_text(
        "<html><body>{% block body %}{% endblock %}</body></html>",
        encoding="utf-8",
    )
    (tpl_dir / "pages" / "about.html").write_text(
        "{% extends 'layouts/base.html' %}{% block body %}"
        "<h1>{{ brand }}</h1><p>{{ msg }}</p>{% endblock %}",
        encoding="utf-8",
    )

    @Controller("/web")
    class PageController:
        def __init__(self, brand: Inject[_BrandService]) -> None:
            self.brand = brand

        @GET("/about", render="template")
        async def about(self, msg: str = "hello") -> Template:
            tpl = Template("pages/about.html", {"brand": self.brand.name(), "msg": msg})
            tpl.set_cookie("seen", "yes", httponly=True, secure=True)
            return tpl

        @GET("/secret", render="template")
        async def secret(self) -> Template:
            identity = require_auth(("pages:read",))
            return Template(
                "pages/about.html", {"brand": self.brand.name(), "msg": identity.subject}
            )

        @GET("/missing-tpl", render="template")
        async def missing_tpl(self) -> Template:
            return Template("pages/does_not_exist.html")

    @GET("/python-home", render="python")
    async def py_home() -> HTML:
        return HTML("<h1>Python Home</h1>")

    @GET("/api/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    app = Shetab(
        config=ShetabConfig(environment="development", debug=True),
        controllers=[PageController],
        routes=[py_home, ping],
        services=[_BrandService],
        middlewares=[auth_middleware(_TokenAuth())],
        security_headers=SecurityHeadersConfig(),
        templates=TemplateConfig(directories=(str(tpl_dir),)),
        auto_discover=False,
    )

    async with (
        app,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        r_about = await client.get("/web/about?msg=<b>XSS</b>")
        assert r_about.status_code == 200
        assert r_about.headers["content-type"].startswith("text/html")
        assert r_about.headers["x-content-type-options"] == "nosniff"
        assert "seen=yes" in r_about.headers["set-cookie"]
        assert "<h1>ShetabWeb</h1><p>&lt;b&gt;XSS&lt;/b&gt;</p>" in r_about.text

        r_unauth = await client.get("/web/secret")
        assert r_unauth.status_code == 401
        assert r_unauth.headers["content-type"].startswith("text/html")

        r_auth = await client.get("/web/secret", headers={"Authorization": "Bearer tpl-token"})
        assert r_auth.status_code == 200
        assert "<p>bob</p>" in r_auth.text

        r_missing = await client.get("/web/missing-tpl")
        assert r_missing.status_code == 500
        assert r_missing.headers["content-type"].startswith("text/html")
        assert "RenderError" in r_missing.text

        r_py = await client.get("/python-home")
        assert r_py.text == "<h1>Python Home</h1>"

        r_api = await client.get("/api/ping")
        assert r_api.json() == {"ok": True}


async def test_aot_template_build_precompiles_and_cli_check_validates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tpl_dir = tmp_path / "templates"
    (tpl_dir / "pages").mkdir(parents=True)
    (tpl_dir / "pages" / "about.html").write_text(
        "<h1>{{ title }}</h1><p>{{ user }}</p>",
        encoding="utf-8",
    )

    pkg_name = "aot_tpl_pkg"
    pkg = tmp_path / pkg_name
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "app.py").write_text(
        """from __future__ import annotations

from shetabpy import (
    GET,
    Inject,
    Scope,
    SecurityHeadersConfig,
    Service,
    Shetab,
    Template,
    TemplateConfig,
)


@Service(scope=Scope.APPLICATION)
class AppTitle:
    def get(self) -> str:
        return "PrecompiledSite"


@GET("/about", render="template")
async def about(title_svc: Inject[AppTitle], user: str = "Guest") -> Template:
    return Template("pages/about.html", {"title": title_svc.get(), "user": user})


@GET("/api/ok")
async def ok() -> dict[str, bool]:
    return {"ok": True}


app = Shetab(
    security_headers=SecurityHeadersConfig(),
    templates=TemplateConfig(directories=("templates",)),
)
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    for name in list(sys.modules):
        if name == pkg_name or name.startswith(f"{pkg_name}."):
            del sys.modules[name]

    assert main(["check", "--scan", f"{pkg_name}.app"]) == 0
    assert "Check passed: 2 route(s)" in capsys.readouterr().out

    bundle = build_application_bundle(scan=[f"{pkg_name}.app"])
    result = build_compiled_artifacts(
        bundle.registry,
        output_dir=Path(".shetab"),
        di_graph=bundle.di_graph,
        app_settings=bundle.app_settings,
    )

    compiled_src = result.compiled_app_path.read_text(encoding="utf-8")
    manifest_src = result.manifest_path.read_text(encoding="utf-8")
    abs_pattern = re.compile(r"(?:[A-Za-z]:[/\\]|/Users/|/home/)")
    assert not abs_pattern.search(compiled_src)
    assert not abs_pattern.search(manifest_src)

    manifest = json.loads(manifest_src)
    assert manifest["templates"] == ["pages/about.html"]
    assert (tmp_path / ".shetab" / "templates").is_dir()

    # Remove source HTML to verify AOT compiled app runs purely from precompiled ModuleLoader.
    (tpl_dir / "pages" / "about.html").unlink()

    spec = importlib.util.spec_from_file_location("aot_tpl_compiled", result.compiled_app_path)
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
        r_about = await client.get("/about?user=<Alice>")
        assert r_about.status_code == 200
        assert r_about.headers["x-content-type-options"] == "nosniff"
        assert r_about.text == "<h1>PrecompiledSite</h1><p>&lt;Alice&gt;</p>"

        r_ok = await client.get("/api/ok")
        assert r_ok.json() == {"ok": True}

    # Test watcher detects template edits.
    rebuilds: list[str] = []
    (tpl_dir / "pages" / "home.html").write_text("<h1>v1</h1>", encoding="utf-8")
    watcher = DevBuildWatcher(
        [f"{pkg_name}.app"],
        Path(".shetab"),
        watch_paths=[pkg],
        extra_watch_paths=[tpl_dir],
        extra_extensions=TEMPLATE_EXTENSIONS,
        rebuild_fn=lambda mods, out: (rebuilds.append(out.as_posix()) or True, "ok"),
        on_event=lambda _msg: None,
    )
    assert watcher.check_once() is False
    (tpl_dir / "pages" / "home.html").write_text("<h1>v2 updated</h1>", encoding="utf-8")
    assert watcher.check_once() is True
    assert rebuilds == [".shetab"]
