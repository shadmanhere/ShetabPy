"""End-to-end integration test verifying examples/multi_mode_app across all rendering modes."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from shetabpy import Shetab
from shetabpy.cli.main import main


def _copy_example_without_node_modules(src: Path, dst: Path) -> None:
    shutil.copytree(
        src,
        dst,
        ignore=shutil.ignore_patterns("node_modules", ".shetab", "__pycache__", ".vite"),
    )


def _link_node_modules(src_example: Path, dst: Path) -> bool:
    src_nm = src_example / "node_modules"
    if not (src_nm / "vite" / "bin" / "vite.js").is_file():
        return False
    dst_nm = dst / "node_modules"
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


def _build_multi_mode_example(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Shetab:
    repo_root = Path(__file__).resolve().parents[2]
    example_src = repo_root / "examples" / "multi_mode_app"
    work_dir = tmp_path / "multi_mode_copy"
    _copy_example_without_node_modules(example_src, work_dir)
    if not _link_node_modules(example_src, work_dir):
        pytest.skip("React/Vite node_modules not installed in examples/multi_mode_app")

    monkeypatch.chdir(work_dir)
    monkeypatch.setattr(sys, "path", [str(work_dir), *sys.path])
    sys.modules.pop("app", None)

    assert main(["check", "--scan", "app"]) == 0
    assert "Check passed: 6 route(s)" in capsys.readouterr().out

    assert main(["build", "--scan", "app", "--ssg"]) == 0
    build_out = capsys.readouterr().out
    assert "2 static page(s)" in build_out

    compiled_path = work_dir / ".shetab" / "compiled_app.py"
    manifest_path = work_dir / ".shetab" / "manifest.json"
    abs_pattern = re.compile(r"(?:[A-Za-z]:[/\\]|/Users/|/home/)")
    assert not abs_pattern.search(compiled_path.read_text(encoding="utf-8"))
    manifest_text = manifest_path.read_text(encoding="utf-8")
    assert not abs_pattern.search(manifest_text)

    manifest = json.loads(manifest_text)
    assert manifest["templates"] == [
        "components/navbar.html",
        "layouts/base.html",
        "pages/about.html",
    ]
    assert manifest["react_pages"] == ["Dashboard"]
    assert len(manifest["ssg_pages"]) == 2

    spec = importlib.util.spec_from_file_location("multi_mode_compiled_app", compiled_path)
    assert spec is not None and spec.loader is not None
    compiled_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(compiled_mod)
    compiled_app = compiled_mod.app
    assert isinstance(compiled_app, Shetab)
    return compiled_app


async def test_multi_mode_example_aot_build_and_full_request_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    compiled_app = _build_multi_mode_example(tmp_path, monkeypatch, capsys)

    async with (
        compiled_app,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=compiled_app),
            base_url="http://testserver",
        ) as client,
    ):
        # 1. Native Python HTML (with XSS escaping)
        r_home = await client.get("/?visitor=<script>xss</script>")
        assert r_home.status_code == 200
        assert r_home.headers["content-type"].startswith("text/html")
        assert r_home.headers["x-content-type-options"] == "nosniff"
        assert "&lt;script&gt;xss&lt;/script&gt;" in r_home.text
        assert "<script>xss</script>" not in r_home.text

        # 2. Precompiled Jinja2 Template
        r_about = await client.get("/about")
        assert r_about.status_code == 200
        assert "About ShetabPy" in r_about.text
        assert "Precompiled Jinja2 ModuleLoader in production" in r_about.text

        # 3. Pre-generated SSG static page
        r_blog = await client.get("/blog/aot-rendering")
        assert r_blog.status_code == 200
        assert "AOT Multi-Mode Rendering in ShetabPy" in r_blog.text

        # 4. Shared JSON API + Auth + SQLAlchemy async DB write
        r_items_before = await client.get("/api/items")
        assert r_items_before.status_code == 200
        assert len(r_items_before.json()) == 2

        r_unauth = await client.post("/api/items", json={"name": "Blocked"})
        assert r_unauth.status_code == 401
        assert r_unauth.headers["content-type"].startswith("application/json")

        r_created = await client.post(
            "/api/items",
            json={"name": "Vite Hydration"},
            headers={"Authorization": "Bearer demo-admin"},
        )
        assert r_created.status_code == 201
        assert r_created.json()["name"] == "Vite Hydration"

        # 5. React SSR sharing the exact same DB + Auth + Security headers + Vite assets + <Image />
        r_dash = await client.get(
            "/dashboard",
            headers={"Authorization": "Bearer demo-admin"},
        )
        assert r_dash.status_code == 200
        assert r_dash.headers["content-type"].startswith("text/html")
        assert "Dashboard for" in r_dash.text
        assert "Admin" in r_dash.text
        assert "Vite Hydration" in r_dash.text
        assert 'href="/dashboard"' in r_dash.text
        assert "/_shetab/image?url=%2Fimages%2Fshetab-banner.png" in r_dash.text
        js_match = re.search(
            r'<script type="module" src="(/_shetab/assets/[^"]+\.js)"',
            r_dash.text,
        )
        assert js_match is not None
        assert (await client.get(js_match.group(1))).status_code == 200

        r_img = await client.get(
            "/_shetab/image?url=/images/shetab-banner.png&w=640&q=75",
            headers={"Accept": "image/webp"},
        )
        assert r_img.status_code == 200
        assert r_img.headers["content-type"] == "image/webp"
