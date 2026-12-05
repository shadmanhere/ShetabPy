"""End-to-end integration tests for React Router DOM and Next.js Pages file-based routing."""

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

from shetabpy import Shetab
from shetabpy.cli.main import main
from shetabpy.exceptions import ConfigurationError
from shetabpy.rendering.react.bundler import ViteBundler
from shetabpy.rendering.react.types import ReactConfig


def _link_example_node_modules(target_root: Path) -> bool:
    repo_root = Path(__file__).resolve().parents[2]
    src_nm = repo_root / "examples" / "multi_mode_app" / "node_modules"
    if not (src_nm / "vite" / "bin" / "vite.js").is_file():
        return False
    if not (src_nm / "react-router-dom" / "package.json").is_file():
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


def _setup_file_routing_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Shetab:
    if not _link_example_node_modules(tmp_path):
        pytest.skip("Vite + react-router-dom not installed in examples/multi_mode_app")

    (tmp_path / "package.json").write_text(
        '{"name": "file-routing-test", "private": true, "type": "module"}\n',
        encoding="utf-8",
    )

    pages = tmp_path / "frontend" / "pages"
    (pages / "blog").mkdir(parents=True)
    (pages / "docs").mkdir(parents=True)
    (pages / "guides").mkdir(parents=True)

    (pages / "_layout.tsx").write_text(
        """import { Link, Outlet } from "react-router-dom";

export default function RootLayout() {
  return (
    <div data-layout="root">
      <nav>
        <Link to="/">Home</Link>
        <Link to="/blog/hello-world">Blog</Link>
        <Link to="/docs/a/b/c">Docs</Link>
      </nav>
      <main>
        <Outlet />
      </main>
    </div>
  );
}
""",
        encoding="utf-8",
    )
    (pages / "index.tsx").write_text(
        """export default function HomePage() {
  return <h1>File Route Index</h1>;
}
""",
        encoding="utf-8",
    )
    (pages / "blog" / "_layout.tsx").write_text(
        """import { Outlet } from "react-router-dom";

export default function BlogLayout() {
  return (
    <section data-layout="blog">
      <Outlet />
    </section>
  );
}
""",
        encoding="utf-8",
    )
    (pages / "blog" / "[slug].tsx").write_text(
        """interface BlogProps {
  params?: { slug?: string };
  serverBadge?: string;
}

export default function BlogPost({ params, serverBadge }: BlogProps) {
  return (
    <article>
      <h2>Post: {params?.slug}</h2>
      {serverBadge ? <span>{serverBadge}</span> : null}
    </article>
  );
}
""",
        encoding="utf-8",
    )
    (pages / "docs" / "[...slug].tsx").write_text(
        """interface DocsProps {
  params?: { slug?: string };
  query?: Record<string, string>;
}

export default function DocsCatchAll({ params, query }: DocsProps) {
  return (
    <div>
      <h2>Docs Path: {params?.slug}</h2>
      {query?.tab ? <p>Tab: {query.tab}</p> : null}
    </div>
  );
}
""",
        encoding="utf-8",
    )
    (pages / "guides" / "[[...slug]].tsx").write_text(
        """interface GuidesProps {
  params?: { slug?: string };
}

export default function GuidesOptional({ params }: GuidesProps) {
  return <h2>Guide: {params?.slug || "root"}</h2>;
}
""",
        encoding="utf-8",
    )
    (pages / "404.tsx").write_text(
        """export default function Custom404() {
  return <h1>Custom React 404</h1>;
}
""",
        encoding="utf-8",
    )

    (tmp_path / "app.py").write_text(
        """from shetabpy import GET, React, ReactConfig, Shetab


@GET("/blog/{slug}", render="react")
async def blog_override(slug: str) -> React:
    return React(
        "blog/[slug]",
        props={"params": {"slug": slug}, "serverBadge": "Python-Controller-Override"},
        title=f"Blog: {slug}",
    )


@GET("/custom-404", render="react")
async def show_custom_404() -> React:
    return React("404", status_code=404, title="Missing Page")


app = Shetab(
    react=ReactConfig(
        frontend_dir="frontend",
        pages_dir="frontend/pages",
        file_routing=True,
        router=True,
    ),
)
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    sys.modules.pop("app", None)

    assert main(["routes", "--scan", "app", "--json"]) == 0
    routes_out = json.loads(capsys.readouterr().out)
    route_paths = {item["path"]: item for item in routes_out}
    assert route_paths["/"]["render_mode"] == "react"
    assert route_paths["/docs/{*slug}"]["render_mode"] == "react"
    assert route_paths["/guides"]["render_mode"] == "react"
    assert route_paths["/guides/{*slug}"]["render_mode"] == "react"
    assert "blog_override" in route_paths["/blog/{slug}"]["handler"]

    assert main(["build", "--scan", "app"]) == 0
    capsys.readouterr()

    compiled_path = tmp_path / ".shetab" / "compiled_app.py"
    manifest_path = tmp_path / ".shetab" / "manifest.json"
    abs_pattern = re.compile(r"(?:[A-Za-z]:[/\\]|/Users/|/home/)")
    assert not abs_pattern.search(compiled_path.read_text(encoding="utf-8"))
    manifest_text = manifest_path.read_text(encoding="utf-8")
    assert not abs_pattern.search(manifest_text)
    manifest = json.loads(manifest_text)
    assert "file_routes" in manifest

    spec = importlib.util.spec_from_file_location("rr_compiled_app", compiled_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert isinstance(mod.app, Shetab)
    return mod.app


def test_file_routing_requires_react_router_dom(tmp_path: Path) -> None:
    pages = tmp_path / "frontend" / "pages"
    pages.mkdir(parents=True)
    (pages / "index.tsx").write_text("export default () => <div />;", encoding="utf-8")
    vite_bin = tmp_path / "node_modules" / "vite" / "bin"
    vite_bin.mkdir(parents=True)
    (vite_bin / "vite.js").write_text("", encoding="utf-8")

    orig_cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        with pytest.raises(ConfigurationError, match="react-router-dom"):
            ViteBundler().build(
                ReactConfig(frontend_dir="frontend", pages_dir="frontend/pages", file_routing=True),
                output_dir=tmp_path / ".shetab",
                pages={"index": "frontend/pages/index.tsx"},
            )
    finally:
        os.chdir(orig_cwd)


async def test_react_router_file_routing_ssr_layouts_catchall_and_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    compiled_app = _setup_file_routing_workspace(tmp_path, monkeypatch, capsys)

    async with (
        compiled_app,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=compiled_app),
            base_url="http://testserver",
        ) as client,
    ):
        # 1. File-based index + RootLayout + React Router <Link href=...>
        r_index = await client.get("/")
        assert r_index.status_code == 200
        assert 'data-layout="root"' in r_index.text
        assert 'href="/blog/hello-world"' in r_index.text
        assert "File Route Index" in r_index.text

        # Verify Vite client bundle serves 200 OK
        js_match = re.search(
            r'<script type="module" src="(/_shetab/assets/[^"]+\.js)"', r_index.text
        )
        assert js_match is not None
        assert (await client.get(js_match.group(1))).status_code == 200

        # 2. Explicit Python controller override on /blog/{slug} wrapped in Root + Blog layouts
        r_blog = await client.get("/blog/hello-world")
        assert r_blog.status_code == 200
        assert 'data-layout="root"' in r_blog.text
        assert 'data-layout="blog"' in r_blog.text
        assert "hello-world" in r_blog.text
        assert "Python-Controller-Override" in r_blog.text

        # 3. Catch-all [...slug] + query params passed to SSR StaticRouter location
        r_docs = await client.get("/docs/getting-started/install/vite?tab=pnpm")
        assert r_docs.status_code == 200
        assert "getting-started/install/vite" in r_docs.text
        assert "pnpm" in r_docs.text

        # 4. Optional catch-all [[...slug]] at both /guides and /guides/a/b
        r_guides_root = await client.get("/guides")
        assert r_guides_root.status_code == 200
        assert "root" in r_guides_root.text

        r_guides_sub = await client.get("/guides/advanced/ssr")
        assert r_guides_sub.status_code == 200
        assert "advanced/ssr" in r_guides_sub.text

        # 5. Custom 404.tsx inside RootLayout
        r_404 = await client.get("/custom-404")
        assert r_404.status_code == 404
        assert 'data-layout="root"' in r_404.text
        assert "Custom React 404" in r_404.text
