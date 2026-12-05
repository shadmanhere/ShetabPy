"""Unit tests for React descriptors, Vite AssetManifest, NodeSSRPool, and ReactRenderer."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from pydantic import BaseModel

from shetabpy import (
    GET,
    HTML,
    AssetManifest,
    NodeSSRPool,
    React,
    ReactConfig,
    ReactRenderer,
    RouteRegistry,
    Shetab,
)
from shetabpy.exceptions import ConfigurationError, RenderError, RouteValidationError


class _DashboardProps(BaseModel):
    user: str
    count: int


def test_react_descriptor_config_and_route_validation() -> None:
    desc = React(
        "Dashboard",
        props=_DashboardProps(user="Alice", count=3),
        title="Dash <Title>",
        meta={"description": 'Hello "World"'},
        status_code=201,
        headers={"X-View": "react"},
    )
    desc.set_cookie("theme", "dark", httponly=True, secure=True)
    assert desc.component == "Dashboard"
    assert desc.props == {"user": "Alice", "count": 3}
    assert desc.status_code == 201
    assert desc.headers.get("x-view") == "react"

    with pytest.raises(RenderError):
        React("   ")

    with pytest.raises(ConfigurationError):
        ReactConfig(ssr_workers=0)
    with pytest.raises(ConfigurationError):
        ReactConfig(assets_url_prefix="assets")

    @GET("/bad-react", render="react")
    async def bad_react() -> str:
        return "raw"

    reg = RouteRegistry()
    with pytest.raises(RouteValidationError, match="render='react'"):
        reg.add_function(bad_react)


def test_asset_manifest_parses_vite_entries_and_transitive_css(tmp_path: Path) -> None:
    manifest_dir = tmp_path / "assets" / ".vite"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "manifest.json").write_text(
        """{
  "hydrate_Dashboard.tsx": {
    "file": "Dashboard-abc123.js",
    "name": "Dashboard",
    "isEntry": true,
    "css": ["Dashboard-111.css"],
    "imports": ["_shared-chunk.js"]
  },
  "_shared-chunk.js": {
    "file": "shared-xyz.js",
    "css": ["shared-000.css"]
  }
}
""",
        encoding="utf-8",
    )

    manifest = AssetManifest.from_assets_dir(tmp_path / "assets")
    js_files, css_files = manifest.resolve_page_assets("Dashboard")
    assert js_files == ("Dashboard-abc123.js",)
    assert css_files == ("shared-000.css", "Dashboard-111.css")

    css_tags, js_tags = manifest.render_tags("Dashboard", assets_url_prefix="/_shetab/assets")
    assert 'href="/_shetab/assets/shared-000.css"' in css_tags
    assert 'href="/_shetab/assets/Dashboard-111.css"' in css_tags
    assert 'src="/_shetab/assets/Dashboard-abc123.js"' in js_tags

    assert AssetManifest.from_assets_dir(tmp_path / "missing").entries == {}


async def test_node_ssr_pool_reuses_worker_recovers_from_crash_and_enforces_timeout(
    tmp_path: Path,
) -> None:
    if shutil.which("node") is None:
        pytest.skip("Node.js executable not available in environment")

    worker_file = tmp_path / "worker.mjs"
    worker_file.write_text(
        """import readline from "node:readline";
const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on("line", (line) => {
  if (!line.trim()) return;
  const req = JSON.parse(line);
  if (req.type === "ping") {
    process.stdout.write(JSON.stringify({ id: req.id, ok: true, pid: process.pid }) + "\\n");
    return;
  }
  if (req.component === "Crash") {
    process.exit(1);
  }
  if (req.component === "Slow") {
    setTimeout(() => {
      process.stdout.write(JSON.stringify({ id: req.id, html: "<div>late</div>" }) + "\\n");
    }, 2000);
    return;
  }
  if (req.component === "Boom") {
    process.stdout.write(JSON.stringify({ id: req.id, error: "Boom in component" }) + "\\n");
    return;
  }
  process.stdout.write(
    JSON.stringify({
      id: req.id,
      html: `<section data-pid="${process.pid}">${req.component}:${req.props.name ?? ""}</section>`,
    }) + "\\n"
  );
});
""",
        encoding="utf-8",
    )

    cfg = ReactConfig(ssr_workers=1, ssr_timeout_seconds=0.35)
    pool = NodeSSRPool(cfg, worker_script=worker_file)
    await pool.startup()
    try:
        pid_1 = await pool.workers[0].ping()
        out_1 = await pool.render("Dashboard", {"name": "Alice"})
        pid_2 = await pool.workers[0].ping()
        out_2 = await pool.render("Dashboard", {"name": "Bob"})
        assert pid_1 is not None
        assert pid_1 == pid_2
        assert f'data-pid="{pid_1}"' in out_1
        assert f'data-pid="{pid_1}"' in out_2

        # Component error surfaces as RenderError without killing worker.
        with pytest.raises(RenderError, match="Boom in component"):
            await pool.render("Boom", {})
        assert await pool.workers[0].ping() == pid_1

        # Worker crash surfaces as RenderError and automatically respawns on next request.
        with pytest.raises(RenderError, match="exited unexpectedly"):
            await pool.render("Crash", {})
        out_after_crash = await pool.render("Dashboard", {"name": "Recovered"})
        assert "Dashboard:Recovered" in out_after_crash

        # Timeout recycles the hung worker cleanly.
        with pytest.raises(RenderError, match="timed out"):
            await pool.render("Slow", {})
        out_after_timeout = await pool.render("Dashboard", {"name": "FastAgain"})
        assert "Dashboard:FastAgain" in out_after_timeout
    finally:
        await pool.shutdown()


async def test_react_renderer_escapes_props_xss_and_python_apps_need_no_node(
    tmp_path: Path,
) -> None:
    manifest = AssetManifest.from_dict(
        {
            "Dashboard": {
                "file": "dash.js",
                "isEntry": True,
                "css": ["dash.css"],
            }
        }
    )
    cfg = ReactConfig(
        assets_url_prefix="/_shetab/assets",
        assets_dir=str(tmp_path / "assets"),
        node_executable="nonexistent-node-executable-12345",
    )
    renderer = ReactRenderer(cfg, manifest=manifest)
    doc = renderer.build_document(
        React(
            "Dashboard",
            props={"bio": '</script><script>alert("xss")</script>\u2028\u2029&'},
            title="Admin <Board>",
            meta={"author": 'A"B'},
        ),
        "<div>SSR Body</div>",
    )
    assert "<title>Admin &lt;Board&gt;</title>" in doc
    assert '<meta name="author" content="A&quot;B">' in doc
    assert '<link rel="stylesheet" href="/_shetab/assets/dash.css">' in doc
    assert '<script type="module" src="/_shetab/assets/dash.js"></script>' in doc
    assert '<div id="root"><div>SSR Body</div></div>' in doc
    assert '<script id="__shetab_props__" type="application/json">' in doc
    assert '</script><script>alert("xss")' not in doc
    assert "\\u003c/script\\u003e" in doc
    assert "\\u2028" in doc
    assert "\\u2029" in doc

    # Non-React app never checks or starts Node.js.
    @GET("/py", render="python")
    async def py_route() -> HTML:
        return HTML("<p>Python only</p>")

    app = Shetab(routes=[py_route], auto_discover=False)
    assert not app.render_registry.has("react")
    assert py_route.__name__ == "py_route"


def test_react_bundler_emits_resilient_error_boundary_and_safe_props_parse(
    tmp_path: Path,
) -> None:
    from shetabpy.rendering.react.bundler import ViteBundler

    fe_dir = tmp_path / "frontend"
    pages_dir = fe_dir / "pages"
    pages_dir.mkdir(parents=True)
    page_file = pages_dir / "Home.tsx"
    page_file.write_text(
        "export default function Home() { return <div>Home</div>; }\n",
        encoding="utf-8",
    )
    vite_bin = fe_dir / "node_modules" / "vite" / "bin" / "vite.js"
    vite_bin.parent.mkdir(parents=True)
    vite_bin.write_text("// stub\n", encoding="utf-8")

    cfg = ReactConfig(frontend_dir=str(fe_dir), pages_dir=str(pages_dir))
    bundler = ViteBundler()
    captured_cmds: list[list[str]] = []

    def fake_run_vite(cmd: list[str]) -> None:
        captured_cmds.append(cmd)

    bundler._run_vite = fake_run_vite  # type: ignore[method-assign]
    (tmp_path / ".shetab" / "assets" / ".vite").mkdir(parents=True)
    (tmp_path / ".shetab" / "assets" / ".vite" / "manifest.json").write_text(
        "{}",
        encoding="utf-8",
    )

    bundler.build(cfg, output_dir=tmp_path / ".shetab", pages={"Home": str(page_file)})

    hydrate_tsx = (tmp_path / ".shetab" / ".vite-entries" / "hydrate_Home.tsx").read_text(
        encoding="utf-8"
    )
    ssr_tsx = (tmp_path / ".shetab" / ".vite-entries" / "ssr-entry.tsx").read_text(
        encoding="utf-8"
    )
    assert len(captured_cmds) == 2
    assert "componentDidCatch" in hydrate_tsx
    assert "fallback?" in hydrate_tsx
    assert "onError?" in hydrate_tsx
    assert "safeParseJsonScript" in hydrate_tsx
    assert "try {" in hydrate_tsx
    assert "componentDidCatch" in ssr_tsx
