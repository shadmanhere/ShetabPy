"""Integration tests for /_shetab/image, disk caching, Jinja2 helpers, and React <Image />."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import subprocess
import sys
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from PIL import Image

from shetabpy import GET, ImageConfig, Shetab, Template, TemplateConfig
from shetabpy.cli.main import main


def _write_sample_png(path: Path, width: int, height: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with Image.new("RGBA", (width, height), color=(30, 144, 255, 255)) as img:
        img.save(path, format="PNG")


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


def _setup_endpoint_app(tmp_path: Path) -> Shetab:
    pub_dir = tmp_path / "public"
    cache_dir = tmp_path / ".shetab" / "cache" / "images"
    tpl_dir = tmp_path / "templates"
    tpl_dir.mkdir(parents=True, exist_ok=True)

    _write_sample_png(pub_dir / "images" / "hero.png", 1200, 600)
    (pub_dir / "images" / "icon.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"></svg>',
        encoding="utf-8",
    )
    (tpl_dir / "gallery.html").write_text(
        "{{ shetab_image('/images/hero.png', 'Gallery Hero', width=640) }}",
        encoding="utf-8",
    )

    @GET("/gallery", render="template")
    async def gallery() -> Template:
        return Template("gallery.html")

    return Shetab(
        routes=[gallery],
        templates=TemplateConfig(directories=(str(tpl_dir),)),
        images=ImageConfig(source_dirs=(str(pub_dir),), cache_dir=str(cache_dir)),
        auto_discover=False,
    )


async def test_image_endpoint_negotiation_resize_cache_head_304_and_singleflight(
    tmp_path: Path,
) -> None:
    app = _setup_endpoint_app(tmp_path)

    async with (
        app,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        # Jinja2 global produces safe <img> wired to /_shetab/image
        r_tpl = await client.get("/gallery")
        assert r_tpl.status_code == 200
        assert 'src="/_shetab/image?url=/images/hero.png' in r_tpl.text
        assert "srcset=" in r_tpl.text

        # First request: cache MISS, resized to 640x320 WebP
        r_miss = await client.get(
            "/_shetab/image?url=/images/hero.png&w=640&q=80",
            headers={"Accept": "image/webp,*/*"},
        )
        assert r_miss.status_code == 200
        assert r_miss.headers["content-type"] == "image/webp"
        assert r_miss.headers["x-shetab-image-cache"] == "MISS"
        assert "Vary" in r_miss.headers or "vary" in r_miss.headers
        etag = r_miss.headers["etag"]

        with Image.open(BytesIO(r_miss.content)) as out_img:
            assert out_img.format == "WEBP"
            assert out_img.size == (640, 320)

        # Second request: cache HIT
        r_hit = await client.get(
            "/_shetab/image?url=/images/hero.png&w=640&q=80",
            headers={"Accept": "image/webp,*/*"},
        )
        assert r_hit.status_code == 200
        assert r_hit.headers["x-shetab-image-cache"] == "HIT"
        assert r_hit.content == r_miss.content

        # Conditional ETag 304 Not Modified
        r_304 = await client.get(
            "/_shetab/image?url=/images/hero.png&w=640&q=80",
            headers={"Accept": "image/webp,*/*", "If-None-Match": etag},
        )
        assert r_304.status_code == 304

        # HEAD returns headers cleanly with empty body
        r_head = await client.head(
            "/_shetab/image?url=/images/hero.png&w=640&q=80",
            headers={"Accept": "image/webp,*/*"},
        )
        assert r_head.status_code == 200
        assert r_head.content == b""

        # Concurrent misses on a fresh size trigger single-flight without error
        r_con = await asyncio.gather(
            *[
                client.get(
                    "/_shetab/image?url=/images/hero.png&w=384&q=75",
                    headers={"Accept": "image/webp"},
                )
                for _ in range(4)
            ]
        )
        assert all(res.status_code == 200 for res in r_con)
        assert len({res.content for res in r_con}) == 1

        # Security / validation failures
        assert (await client.get("/_shetab/image?url=/images/hero.png&w=777")).status_code == 400
        assert (await client.get("/_shetab/image?url=/images/icon.svg&w=64")).status_code == 400
        assert (await client.get("/_shetab/image?url=/../secret.png&w=64")).status_code == 404


async def test_svg_allowed_includes_csp_sandbox_headers(tmp_path: Path) -> None:
    pub = tmp_path / "public"
    pub.mkdir(parents=True, exist_ok=True)
    (pub / "icon.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16"></svg>',
        encoding="utf-8",
    )

    app = Shetab(
        images=ImageConfig(
            source_dirs=(str(pub),),
            cache_dir=str(tmp_path / ".shetab" / "cache"),
            dangerously_allow_svg=True,
        ),
        auto_discover=False,
    )
    async with (
        app,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        res = await client.get("/_shetab/image?url=/icon.svg&w=64")
        assert res.status_code == 200
        assert res.headers["content-type"] == "image/svg+xml"
        assert "script-src 'none'" in res.headers["content-security-policy"]
        assert "attachment" in res.headers["content-disposition"]
        assert res.headers["x-content-type-options"] == "nosniff"


def _build_aot_react_image_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Shetab:
    if not _link_example_node_modules(tmp_path):
        pytest.skip("Vite + React node_modules not installed in examples/multi_mode_app")

    (tmp_path / "package.json").write_text(
        '{"name": "shetab-image-react-test", "private": true, "type": "module"}\n',
        encoding="utf-8",
    )
    _write_sample_png(tmp_path / "public" / "images" / "banner.png", 960, 480)
    pages_dir = tmp_path / "frontend" / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)
    (pages_dir / "Showcase.tsx").write_text(
        """import Image from "shetabpy/image";

export default function Showcase() {
  return (
    <main>
      <h1>Media Showcase</h1>
      <Image
        src="/images/banner.png"
        alt="Shetab Banner"
        width={640}
        sizes="100vw"
        placeholder="blur"
        priority
      />
    </main>
  );
}
""",
        encoding="utf-8",
    )

    (tmp_path / "app.py").write_text(
        """from shetabpy import GET, ImageConfig, React, ReactConfig, Shetab


@GET("/showcase", render="react")
async def showcase() -> React:
    return React("Showcase", title="Image Showcase")


app = Shetab(
    react=ReactConfig(frontend_dir="frontend", pages_dir="frontend/pages"),
    images=ImageConfig(source_dirs=("public",)),
)
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    sys.modules.pop("app", None)

    assert main(["build", "--scan", "app"]) == 0
    capsys.readouterr()

    compiled_path = tmp_path / ".shetab" / "compiled_app.py"
    img_manifest_path = tmp_path / ".shetab" / "image-manifest.json"
    abs_pattern = re.compile(r"(?:[A-Za-z]:[/\\]|/Users/|/home/)")
    assert not abs_pattern.search(compiled_path.read_text(encoding="utf-8"))
    manifest_text = img_manifest_path.read_text(encoding="utf-8")
    assert not abs_pattern.search(manifest_text)
    img_manifest = json.loads(manifest_text)
    assert img_manifest["/images/banner.png"]["width"] == 960
    assert img_manifest["/images/banner.png"]["height"] == 480
    assert img_manifest["/images/banner.png"]["blur_data_url"].startswith("data:image/")

    spec = importlib.util.spec_from_file_location("aot_img_compiled_app", compiled_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert isinstance(mod.app, Shetab)
    return mod.app


async def test_aot_react_image_component_ssr_and_optimizer_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    compiled_app = _build_aot_react_image_app(tmp_path, monkeypatch, capsys)

    async with (
        compiled_app,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=compiled_app),
            base_url="http://testserver",
        ) as client,
    ):
        r_page = await client.get("/showcase")
        assert r_page.status_code == 200
        assert 'alt="Shetab Banner"' in r_page.text
        assert "/_shetab/image?url=%2Fimages%2Fbanner.png&amp;w=640&amp;q=75" in r_page.text
        assert 'width="640"' in r_page.text
        assert 'height="320"' in r_page.text
        assert "data:image/" in r_page.text

        r_img = await client.get(
            "/_shetab/image?url=/images/banner.png&w=640&q=75",
            headers={"Accept": "image/webp"},
        )
        assert r_img.status_code == 200
        assert r_img.headers["content-type"] == "image/webp"
        with Image.open(BytesIO(r_img.content)) as resized:
            assert resized.size == (640, 320)
