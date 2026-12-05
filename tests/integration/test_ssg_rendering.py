"""Integration tests for Static Site Generation (SSG) and unified AOT static dispatch."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from shetabpy import (
    GET,
    HTML,
    POST,
    Inject,
    Scope,
    Service,
    Shetab,
    Template,
    TemplateConfig,
)
from shetabpy.cli.main import main
from shetabpy.core.compiler import build_application_bundle, build_compiled_artifacts
from shetabpy.exceptions import RouteValidationError


def _link_example_node_modules(target_root: Path) -> bool:
    repo_root = Path(__file__).resolve().parents[2]
    src_nm = repo_root / "examples" / "multi_mode_app" / "node_modules"
    if not (src_nm / "vite" / "bin" / "vite.js").is_file():
        return False
    dst_nm = target_root / "node_modules"
    if dst_nm.exists():
        return True
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(dst_nm), str(src_nm)],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0
    dst_nm.symlink_to(src_nm, target_is_directory=True)
    return True


def test_ssg_decorator_and_registry_validation() -> None:
    def slugs() -> list[str]:
        return ["a"]

    with pytest.raises(RouteValidationError, match="static_paths"):
        GET("/blog/{slug}", render="python", static_paths=slugs)

    with pytest.raises(RouteValidationError, match="GET routes"):
        POST("/pricing", render="ssg")

    @GET("/blog/{slug}", render="ssg")
    async def missing_paths(slug: str) -> HTML:
        return HTML(f"<p>{slug}</p>")

    with pytest.raises(RouteValidationError, match="static_paths"):
        Shetab(routes=[missing_paths], auto_discover=False)


async def test_ssg_in_memory_dev_mode_renders_dynamically(tmp_path: Path) -> None:
    tpl_dir = tmp_path / "templates"
    tpl_dir.mkdir()
    (tpl_dir / "post.html").write_text("<article>{{ slug }}</article>", encoding="utf-8")

    @Service(scope=Scope.APPLICATION)
    class PostRepo:
        def all_slugs(self) -> list[str]:
            return ["hello", "aot"]

    async def post_slugs(repo: Inject[PostRepo]) -> list[str]:
        return repo.all_slugs()

    @GET("/pricing", render="ssg")
    async def pricing() -> HTML:
        return HTML("<h1>Pricing</h1>")

    @GET("/blog/{slug}", render="ssg", static_paths=post_slugs)
    async def blog_post(slug: str) -> Template:
        return Template("post.html", {"slug": slug})

    app = Shetab(
        routes=[pricing, blog_post],
        services=[PostRepo],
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
        r1 = await client.get("/pricing")
        assert r1.status_code == 200
        assert r1.text == "<h1>Pricing</h1>"

        r2 = await client.get("/blog/hello")
        assert r2.status_code == 200
        assert r2.text == "<article>hello</article>"


async def test_aot_ssg_build_serves_static_html_with_zero_controller_invocations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tpl_dir = tmp_path / "templates"
    tpl_dir.mkdir()
    (tpl_dir / "about.html").write_text("<section>About {{ site }}</section>", encoding="utf-8")

    pkg_name = "aot_ssg_pkg"
    pkg = tmp_path / pkg_name
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "app.py").write_text(
        """from __future__ import annotations

from shetabpy import (
    GET,
    HTML,
    Inject,
    Scope,
    SecurityHeadersConfig,
    Service,
    Shetab,
    Template,
    TemplateConfig,
)

CALL_COUNTS: dict[str, int] = {"pricing": 0, "about": 0, "blog": 0}


@Service(scope=Scope.APPLICATION)
class BlogRepo:
    def slugs(self) -> list[dict[str, str]]:
        return [{"slug": "intro"}, {"slug": "aot-guide"}]

    def title_for(self, slug: str) -> str:
        return f"Post: {slug.upper()}"


async def get_blog_paths(repo: Inject[BlogRepo]) -> list[dict[str, str]]:
    return repo.slugs()


@GET("/pricing", render="ssg")
async def pricing() -> HTML:
    CALL_COUNTS["pricing"] += 1
    return HTML("<h1>Pricing Plans</h1>")


@GET("/about-static", render="ssg")
def about_static() -> Template:
    CALL_COUNTS["about"] += 1
    return Template("about.html", {"site": "ShetabPy"})


@GET("/blog/{slug}", render="ssg", static_paths=get_blog_paths)
async def blog_post(slug: str, repo: Inject[BlogRepo]) -> HTML:
    CALL_COUNTS["blog"] += 1
    return HTML(f"<article>{repo.title_for(slug)}</article>")


@GET("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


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

    rc = main(["build", "--scan", f"{pkg_name}.app", "--ssg"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "4 static page(s)" in out

    app_mod = sys.modules[f"{pkg_name}.app"]
    # Controllers ran exactly once per generated page during build.
    assert app_mod.CALL_COUNTS == {"pricing": 1, "about": 1, "blog": 2}
    app_mod.CALL_COUNTS["pricing"] = 0
    app_mod.CALL_COUNTS["about"] = 0
    app_mod.CALL_COUNTS["blog"] = 0

    compiled_src = (tmp_path / ".shetab" / "compiled_app.py").read_text(encoding="utf-8")
    manifest_src = (tmp_path / ".shetab" / "manifest.json").read_text(encoding="utf-8")
    abs_pattern = re.compile(r"(?:[A-Za-z]:[/\\]|/Users/|/home/)")
    assert not abs_pattern.search(compiled_src)
    assert not abs_pattern.search(manifest_src)

    manifest = json.loads(manifest_src)
    ssg_urls = {entry["url_path"]: entry["file_path"] for entry in manifest["ssg_pages"]}
    assert ssg_urls == {
        "/about-static": ".shetab/static/about-static/index.html",
        "/blog/aot-guide": ".shetab/static/blog/aot-guide/index.html",
        "/blog/intro": ".shetab/static/blog/intro/index.html",
        "/pricing": ".shetab/static/pricing/index.html",
    }

    spec = importlib.util.spec_from_file_location(
        "aot_ssg_compiled",
        tmp_path / ".shetab" / "compiled_app.py",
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
        r_pricing = await client.get("/pricing")
        assert r_pricing.status_code == 200
        assert r_pricing.text == "<h1>Pricing Plans</h1>"
        assert r_pricing.headers["x-content-type-options"] == "nosniff"
        etag = r_pricing.headers["etag"]

        r_304 = await client.get("/pricing", headers={"If-None-Match": etag})
        assert r_304.status_code == 304

        r_head = await client.head("/pricing")
        assert r_head.status_code == 200
        assert r_head.content == b""

        r_about = await client.get("/about-static")
        assert r_about.status_code == 200
        assert r_about.text == "<section>About ShetabPy</section>"

        r_blog = await client.get("/blog/aot-guide")
        assert r_blog.status_code == 200
        assert r_blog.text == "<article>Post: AOT-GUIDE</article>"

        r_405 = await client.post("/blog/aot-guide")
        assert r_405.status_code == 405

        r_404 = await client.get("/blog/not-generated")
        assert r_404.status_code == 404

        r_api = await client.get("/api/health")
        assert r_api.json() == {"status": "ok"}

    # Critical SSG guarantee: zero Python controller invocations at request time.
    assert app_mod.CALL_COUNTS == {"pricing": 0, "about": 0, "blog": 0}


async def test_react_ssg_pre_renders_at_build_time_without_runtime_node(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not _link_example_node_modules(tmp_path):
        pytest.skip("React/Vite node_modules not installed in examples/multi_mode_app")

    fe_dir = tmp_path / "frontend"
    (fe_dir / "pages").mkdir(parents=True)
    (fe_dir / "pages" / "Landing.tsx").write_text(
        """import React from "react";

export default function Landing({ headline }: { headline: string }) {
  return <main><h1>{headline}</h1></main>;
}
""",
        encoding="utf-8",
    )

    pkg_name = "aot_react_ssg_pkg"
    pkg = tmp_path / pkg_name
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "app.py").write_text(
        """from __future__ import annotations

from shetabpy import GET, React, ReactConfig, Shetab

CALLS = 0


@GET("/", render="ssg")
async def landing() -> React:
    global CALLS
    CALLS += 1
    return React("Landing", props={"headline": "Static React Hero"}, title="Landing")


app = Shetab(react=ReactConfig(frontend_dir="frontend", pages_dir="frontend/pages"))
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    for name in list(sys.modules):
        if name == pkg_name or name.startswith(f"{pkg_name}."):
            del sys.modules[name]

    bundle = build_application_bundle(scan=[f"{pkg_name}.app"])
    result = build_compiled_artifacts(
        bundle.registry,
        output_dir=Path(".shetab"),
        di_graph=bundle.di_graph,
        app_settings=bundle.app_settings,
    )
    assert result.ssg_count == 1
    compiled_src = result.compiled_app_path.read_text(encoding="utf-8")
    # Pure SSG React does not spawn NodeSSRPool at runtime.
    assert "NodeSSRPool" not in compiled_src
    assert not re.search(r"(?:[A-Za-z]:[/\\]|/Users/|/home/)", compiled_src)

    app_mod = sys.modules[f"{pkg_name}.app"]
    app_mod.__dict__["CALLS"] = 0

    spec = importlib.util.spec_from_file_location(
        "aot_react_ssg_compiled", result.compiled_app_path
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
        r_root = await client.get("/")
        assert r_root.status_code == 200
        assert "<h1>Static React Hero</h1>" in r_root.text
        js_match = re.search(
            r'<script type="module" src="(/_shetab/assets/[^"]+\.js)"', r_root.text
        )
        assert js_match is not None
        r_asset = await client.get(js_match.group(1))
        assert r_asset.status_code == 200

    assert app_mod.__dict__["CALLS"] == 0
