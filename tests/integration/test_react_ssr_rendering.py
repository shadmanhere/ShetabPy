"""Integration tests for Vite bundling, React SSR, hydration assets, and AOT builds."""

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

from shetabpy import GET, React, RouteRegistry, Shetab
from shetabpy.cli.main import main
from shetabpy.cli.watcher import DevBuildWatcher
from shetabpy.core.compiler import build_application_bundle, build_compiled_artifacts
from shetabpy.exceptions import CompilationError
from shetabpy.rendering.react import FRONTEND_EXTENSIONS, ReactConfig
from shetabpy.rendering.react.bundler import validate_react_references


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


async def test_vite_react_ssr_hydration_assets_and_aot_compiled_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if not _link_example_node_modules(tmp_path):
        pytest.skip("React/Vite node_modules not installed in examples/multi_mode_app")

    fe_dir = tmp_path / "frontend"
    (fe_dir / "components").mkdir(parents=True)
    (fe_dir / "pages").mkdir(parents=True)
    (fe_dir / "styles.css").write_text(".dash { color: #0f172a; }\n", encoding="utf-8")
    (fe_dir / "components" / "Navbar.tsx").write_text(
        """import React from "react";

export function Navbar({ site }: { site: string }) {
  return <nav data-nav="true">{site}</nav>;
}
""",
        encoding="utf-8",
    )
    (fe_dir / "pages" / "Dashboard.tsx").write_text(
        """import React, { useState } from "react";
import "../styles.css";
import { Navbar } from "../components/Navbar";

export default function Dashboard({ user, count }: { user: string; count: number }) {
  const [clicks, setClicks] = useState(count);
  return (
    <div className="dash">
      <Navbar site="ShetabPortal" />
      <h1>Dashboard for {user}</h1>
      <button onClick={() => setClicks((c) => c + 1)}>Clicks: {clicks}</button>
    </div>
  );
}
""",
        encoding="utf-8",
    )
    (fe_dir / "pages" / "Broken.tsx").write_text(
        """import React from "react";

export default function Broken(): React.ReactElement {
  throw new Error("Simulated SSR crash");
}
""",
        encoding="utf-8",
    )

    pkg_name = "aot_react_pkg"
    pkg = tmp_path / pkg_name
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "app.py").write_text(
        """from __future__ import annotations

from shetabpy import (
    GET,
    Inject,
    React,
    ReactConfig,
    Scope,
    SecurityHeadersConfig,
    Service,
    Shetab,
)


@Service(scope=Scope.APPLICATION)
class PortalInfo:
    def label(self) -> str:
        return "Portal"


@GET("/dashboard", render="react")
async def dashboard(info: Inject[PortalInfo], user: str = "Admin") -> React:
    resp = React(
        "Dashboard",
        props={"user": f"{info.label()}:{user}", "count": 5},
        title="Dashboard",
    )
    resp.set_cookie("ui", "modern", httponly=True, secure=True)
    return resp


@GET("/broken", render="react")
async def broken() -> React:
    return React("Broken")


@GET("/api/ping")
async def ping() -> dict[str, bool]:
    return {"ok": True}


app = Shetab(
    security_headers=SecurityHeadersConfig(),
    react=ReactConfig(frontend_dir="frontend", pages_dir="frontend/pages"),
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
    assert "Check passed: 3 route(s)" in capsys.readouterr().out

    bundle = build_application_bundle(scan=[f"{pkg_name}.app"])

    # Missing React page reference fails static validation.
    @GET("/missing-react", render="react")
    async def missing_react() -> React:
        return React("DoesNotExist")

    bad_reg = RouteRegistry()
    bad_reg.add_function(missing_react)
    with pytest.raises(CompilationError, match="missing React page 'DoesNotExist'"):
        validate_react_references(bad_reg.freeze(), ReactConfig())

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
    assert manifest["react_pages"] == ["Broken", "Dashboard"]
    assert (tmp_path / ".shetab" / "ssr" / "worker.mjs").is_file()
    assert (tmp_path / ".shetab" / "ssr" / "ssr-entry.mjs").is_file()

    spec = importlib.util.spec_from_file_location("aot_react_compiled", result.compiled_app_path)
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
        r_dash = await client.get("/dashboard?user=</script><script>alert(1)</script>")
        assert r_dash.status_code == 200
        assert r_dash.headers["content-type"].startswith("text/html")
        assert r_dash.headers["x-content-type-options"] == "nosniff"
        assert "ui=modern" in r_dash.headers["set-cookie"]

        html_body = r_dash.text
        assert '<nav data-nav="true">ShetabPortal</nav>' in html_body
        assert "Dashboard for" in html_body
        assert "Portal:&lt;/script&gt;&lt;script&gt;alert(1)&lt;/script&gt;" in html_body
        assert "Clicks: <!-- -->5</button>" in html_body or "Clicks: 5</button>" in html_body
        assert '<script id="__shetab_props__" type="application/json">' in html_body
        assert "</script><script>alert(1)</script>" not in html_body
        assert "\\u003c/script\\u003e" in html_body

        # Verify Vite-generated CSS and JS hydration assets are served over /_shetab/assets.
        js_match = re.search(r'<script type="module" src="(/_shetab/assets/[^"]+\.js)"', html_body)
        css_match = re.search(
            r'<link rel="stylesheet" href="(/_shetab/assets/[^"]+\.css)"', html_body
        )
        assert js_match is not None
        assert css_match is not None

        r_js = await client.get(js_match.group(1))
        assert r_js.status_code == 200
        assert r_js.headers["content-type"] == "application/javascript; charset=utf-8"
        assert "immutable" in r_js.headers["cache-control"]
        assert "__shetab_props__" in r_js.text

        r_css = await client.get(css_match.group(1))
        assert r_css.status_code == 200
        assert r_css.headers["content-type"] == "text/css; charset=utf-8"
        assert ".dash" in r_css.text

        # SSR component failure returns HTML 500 error page with security headers.
        r_broken = await client.get("/broken")
        assert r_broken.status_code == 500
        assert r_broken.headers["content-type"].startswith("text/html")
        assert r_broken.headers["x-frame-options"] == "DENY"

        # JSON route coexists cleanly in the same app.
        r_ping = await client.get("/api/ping")
        assert r_ping.status_code == 200
        assert r_ping.json() == {"ok": True}

    # Verify DevBuildWatcher detects .tsx frontend edits.
    rebuilds: list[str] = []
    watcher = DevBuildWatcher(
        [f"{pkg_name}.app"],
        Path(".shetab"),
        watch_paths=[pkg],
        extra_watch_paths=[fe_dir],
        extra_extensions=FRONTEND_EXTENSIONS,
        rebuild_fn=lambda mods, out: (rebuilds.append(out.as_posix()) or True, "ok"),
        on_event=lambda _msg: None,
    )
    assert watcher.check_once() is False
    (fe_dir / "styles.css").write_text(
        ".dash { color: #1e293b; background: #fff; }\n", encoding="utf-8"
    )
    assert watcher.check_once() is True
    assert rebuilds == [".shetab"]
