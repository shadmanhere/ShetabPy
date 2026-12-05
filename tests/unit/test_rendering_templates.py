"""Unit tests for Jinja2 template rendering, escaping, precompilation, and isolation."""

from __future__ import annotations

import builtins
import sys
from pathlib import Path
from typing import cast

import pytest

from shetabpy import (
    GET,
    HTML,
    JinjaTemplateEngine,
    SafeHTML,
    Shetab,
    Template,
    TemplateConfig,
    safe_html,
)
from shetabpy.core.asgi import ASGIEvent, HTTPScope
from shetabpy.exceptions import (
    CompilationError,
    ConfigurationError,
    RenderError,
    RouteValidationError,
)
from shetabpy.rendering.templates import (
    discover_templates,
    precompile_templates,
    validate_template_references,
)
from shetabpy.routing.registry import RouteRegistry


def _write_sample_templates(tpl_dir: Path) -> None:
    (tpl_dir / "layouts").mkdir(parents=True, exist_ok=True)
    (tpl_dir / "components").mkdir(parents=True, exist_ok=True)
    (tpl_dir / "pages").mkdir(parents=True, exist_ok=True)

    (tpl_dir / "layouts" / "base.html").write_text(
        """<!DOCTYPE html>
<html>
<head><title>{% block title %}App{% endblock %}</title></head>
<body>
  {% include "components/navbar.html" %}
  <main>{% block content %}{% endblock %}</main>
</body>
</html>
""",
        encoding="utf-8",
    )
    (tpl_dir / "components" / "navbar.html").write_text(
        "<nav>{{ site_name | default('ShetabPy') }}</nav>",
        encoding="utf-8",
    )
    (tpl_dir / "components" / "macros.html").write_text(
        '{% macro pill(label) %}<span class="pill">{{ label }}</span>{% endmacro %}',
        encoding="utf-8",
    )
    (tpl_dir / "pages" / "home.html").write_text(
        """{% extends "layouts/base.html" %}
{% from "components/macros.html" import pill %}
{% block title %}{{ title }}{% endblock %}
{% block content %}
  <h1>{{ title }}</h1>
  <div>{{ trusted_badge }}</div>
  {% if items %}
    <ul>{% for item in items %}<li>{{ pill(item) }}</li>{% endfor %}</ul>
  {% else %}
    <p>Empty</p>
  {% endif %}
{% endblock %}
""",
        encoding="utf-8",
    )


def _make_scope(path: str = "/") -> HTTPScope:
    return {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": path,
        "query_string": b"",
        "headers": (),
    }


async def _empty_receive() -> ASGIEvent:
    return {"type": "http.disconnect"}


def test_template_descriptor_and_config_validation() -> None:
    tpl = Template("pages/home.html", {"title": "Hi"}, status_code=201, headers={"X-Tpl": "1"})
    tpl.set_cookie("pref", "dark", httponly=True, secure=True)
    assert tpl.name == "pages/home.html"
    assert tpl.context == {"title": "Hi"}
    assert tpl.status_code == 201
    assert tpl.headers.get("x-tpl") == "1"

    with pytest.raises(RenderError):
        Template("   ")

    with pytest.raises(ConfigurationError):
        TemplateConfig(directories=())
    with pytest.raises(ConfigurationError):
        TemplateConfig(directories=("",))
    with pytest.raises(ConfigurationError):
        TemplateConfig(compiled_dir="  ")


async def test_jinja_engine_inheritance_includes_macros_escaping_and_errors(
    tmp_path: Path,
) -> None:
    tpl_dir = tmp_path / "templates"
    _write_sample_templates(tpl_dir)

    engine = JinjaTemplateEngine(TemplateConfig(directories=(str(tpl_dir),), auto_reload=True))
    assert engine.using_precompiled is False

    tpl = Template(
        "pages/home.html",
        {
            "title": "Welcome <script>alert(1)</script>",
            "site_name": "MySite",
            "trusted_badge": safe_html("<strong>Verified</strong>"),
            "items": ["alpha", "<b>beta</b>"],
        },
        headers={"X-Template": "home"},
    )
    events: list[dict[str, object]] = []

    async def send(msg: dict[str, object]) -> None:
        events.append(msg)

    await engine.render(
        tpl, scope=_make_scope("/"), receive=_empty_receive, send=send, status_code=200
    )
    assert events[0]["status"] == 201 or events[0]["status"] == 200
    body = cast("bytes", events[1]["body"]).decode("utf-8")
    assert "<nav>MySite</nav>" in body
    assert "<title>Welcome &lt;script&gt;alert(1)&lt;/script&gt;</title>" in body
    assert "<script>alert(1)</script>" not in body
    assert "<div><strong>Verified</strong></div>" in body
    assert '<span class="pill">alpha</span>' in body
    assert '<span class="pill">&lt;b&gt;beta&lt;/b&gt;</span>' in body

    # Dev auto_reload picks up template edits.
    (tpl_dir / "components" / "navbar.html").write_text("<nav>ReloadedNav</nav>", encoding="utf-8")
    reloaded = engine.render_to_string("pages/home.html", {"title": "T", "items": []})
    assert "<nav>ReloadedNav</nav>" in reloaded
    assert "<p>Empty</p>" in reloaded

    # Missing template raises RenderError.
    with pytest.raises(RenderError, match="was not found"):
        await engine.render(
            Template("pages/missing.html"),
            scope=_make_scope("/"),
            receive=_empty_receive,
            send=send,
            status_code=200,
        )

    # Wrong return value raises RenderError.
    with pytest.raises(RenderError, match="unsupported type"):
        await engine.render(
            {"not": "template"},
            scope=_make_scope("/"),
            receive=_empty_receive,
            send=send,
            status_code=200,
        )


def test_template_discovery_validation_and_aot_precompilation(tmp_path: Path) -> None:
    tpl_dir = tmp_path / "templates"
    _write_sample_templates(tpl_dir)
    compiled_dir = tmp_path / ".shetab" / "templates"

    discovered = discover_templates([str(tpl_dir)])
    assert discovered == (
        "components/macros.html",
        "components/navbar.html",
        "layouts/base.html",
        "pages/home.html",
    )

    @GET("/home", render="template")
    async def home() -> Template:
        return Template("pages/home.html", {"title": "Home"})

    @GET("/broken", render="template")
    async def broken() -> Template:
        return Template("pages/nope.html")

    @GET("/bad-ann", render="template")
    async def bad_ann() -> str:
        return "raw"

    with pytest.raises(RouteValidationError, match="render='template'"):
        bad_reg = RouteRegistry()
        bad_reg.add_function(bad_ann)

    cfg = TemplateConfig(directories=(str(tpl_dir),))
    ok_reg = RouteRegistry()
    ok_reg.add_function(home)
    assert validate_template_references(ok_reg.freeze(), cfg) == discovered

    err_reg = RouteRegistry()
    err_reg.add_function(broken)
    with pytest.raises(CompilationError, match=r"missing template 'pages/nope\.html'"):
        validate_template_references(err_reg.freeze(), cfg)

    precompiled_names = precompile_templates(cfg, compiled_dir)
    assert precompiled_names == discovered
    assert list(compiled_dir.glob("tmpl_*.py"))

    prod_engine = JinjaTemplateEngine(
        TemplateConfig(
            directories=(str(tpl_dir),),
            auto_reload=False,
            compiled_dir=str(compiled_dir),
        )
    )
    assert prod_engine.using_precompiled is True

    # Delete source templates to prove runtime uses precompiled ModuleLoader, not disk HTML.
    for p in sorted(tpl_dir.rglob("*.html")):
        p.unlink()

    rendered = prod_engine.render_to_string(
        "pages/home.html",
        {"title": "Compiled", "trusted_badge": SafeHTML("<i>AOT</i>"), "items": ["x"]},
    )
    assert "<h1>Compiled</h1>" in rendered
    assert "<div><i>AOT</i></div>" in rendered


async def test_python_only_app_never_imports_jinja2_and_missing_extra_raises_config_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_import = builtins.__import__

    def guarded_import(
        name: str,
        globals_: object = None,
        locals_: object = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> object:
        if name == "jinja2" or name.startswith("jinja2."):
            raise ImportError("jinja2 disabled for test")
        return real_import(
            name,
            cast("dict[str, object] | None", globals_),
            cast("dict[str, object] | None", locals_),
            fromlist,
            level,
        )

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    monkeypatch.delitem(sys.modules, "jinja2", raising=False)

    @GET("/", render="python")
    async def index() -> HTML:
        return HTML("<p>No Jinja needed</p>")

    app = Shetab(routes=[index], auto_discover=False)
    assert not app.render_registry.has("template")

    @GET("/tpl", render="template")
    async def tpl_route() -> Template:
        return Template("home.html")

    with pytest.raises(ConfigurationError, match="shetabpy\\[templates\\]"):
        Shetab(routes=[tpl_route], auto_discover=False)
