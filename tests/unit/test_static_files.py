"""Unit and integration tests for static file serving, prefix mounts, and HTTP HEAD."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import httpx
import pytest

from shetabpy import GET, HEAD, HTML, Router, Shetab, StaticMount
from shetabpy.core.compiler import build_application_bundle, build_compiled_artifacts
from shetabpy.exceptions import ConfigurationError, RouteValidationError


async def test_static_file_serving_etag_head_mime_and_precedence(tmp_path: Path) -> None:
    assets_dir = tmp_path / "assets"
    assets_dir.mkdir()
    (assets_dir / "app.js").write_text("console.log('hi');", encoding="utf-8")
    (assets_dir / "style.css").write_text("body { color: #111; }", encoding="utf-8")
    (assets_dir / "large.bin").write_bytes(b"x" * 150_000)

    site_dir = tmp_path / "site"
    site_dir.mkdir()
    (site_dir / "index.html").write_text("<h1>Static Home</h1>", encoding="utf-8")

    @GET("/api/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    @GET("/hello/{name}", render="python")
    async def hello(name: str) -> HTML:
        return HTML(f"<p>Hello {name}</p>")

    @HEAD("/custom-head")
    async def custom_head() -> HTML:
        return HTML("ignored", headers={"X-Head": "custom"})

    router = Router(prefix="/r")

    @router.head("/probe")
    async def probe() -> HTML:
        return HTML("ignored", headers={"X-Probe": "1"})

    app = Shetab(
        routes=[ping, hello, custom_head],
        routers=[router],
        static_mounts=[
            StaticMount(
                url_prefix="/_shetab/assets",
                directory=str(assets_dir),
                immutable=True,
            ),
            StaticMount(
                url_prefix="/",
                directory=str(site_dir),
                html=True,
                cache_control="public, max-age=60",
            ),
        ],
        auto_discover=False,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # Dynamic API and HTML routes take precedence over `/` static mount.
        r_api = await client.get("/api/ping")
        assert r_api.status_code == 200
        assert r_api.json() == {"ok": True}

        # Implicit HEAD on GET route preserves headers and omits body.
        r_head_get = await client.head("/hello/alice")
        assert r_head_get.status_code == 200
        assert r_head_get.headers["content-type"].startswith("text/html")
        assert r_head_get.content == b""

        # Explicit @HEAD and Router.head routes omit body.
        r_head_custom = await client.head("/custom-head")
        assert r_head_custom.status_code == 200
        assert r_head_custom.headers["x-head"] == "custom"
        assert r_head_custom.content == b""

        r_probe = await client.head("/r/probe")
        assert r_probe.status_code == 200
        assert r_probe.headers["x-probe"] == "1"
        assert r_probe.content == b""

        # Static MIME types, immutable cache control, ETag, and 304.
        r_js = await client.get("/_shetab/assets/app.js")
        assert r_js.status_code == 200
        assert r_js.headers["content-type"] == "application/javascript; charset=utf-8"
        assert r_js.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert r_js.text == "console.log('hi');"
        etag = r_js.headers["etag"]

        r_304 = await client.get("/_shetab/assets/app.js", headers={"If-None-Match": etag})
        assert r_304.status_code == 304
        assert r_304.content == b""

        r_css = await client.get("/_shetab/assets/style.css")
        assert r_css.status_code == 200
        assert r_css.headers["content-type"] == "text/css; charset=utf-8"

        # Chunked large static file + HEAD on static file.
        r_big = await client.get("/_shetab/assets/large.bin")
        assert r_big.status_code == 200
        assert len(r_big.content) == 150_000

        r_big_head = await client.head("/_shetab/assets/large.bin")
        assert r_big_head.status_code == 200
        assert r_big_head.headers["content-length"] == "150000"
        assert r_big_head.content == b""

        # Root static mount with html=True resolves index.html.
        r_idx = await client.get("/")
        assert r_idx.status_code == 200
        assert r_idx.headers["content-type"] == "text/html; charset=utf-8"
        assert r_idx.text == "<h1>Static Home</h1>"

        # Non-GET/HEAD on existing static file -> 405 Allow: GET, HEAD.
        r_post_static = await client.post("/_shetab/assets/app.js")
        assert r_post_static.status_code == 405
        assert r_post_static.headers["allow"] == "GET, HEAD"

        # Missing method on dynamic POST-less route -> 405 preserves registered Allow.
        r_post_api = await client.post("/api/ping")
        assert r_post_api.status_code == 405
        assert r_post_api.headers["allow"] == "GET"


async def test_static_path_traversal_and_symlink_guards(tmp_path: Path) -> None:
    pub_dir = tmp_path / "public"
    pub_dir.mkdir()
    (pub_dir / "ok.txt").write_text("safe", encoding="utf-8")
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP_SECRET", encoding="utf-8")

    symlink_path = pub_dir / "escape.txt"
    try:
        symlink_path.symlink_to(secret)
        symlink_created = True
    except OSError:
        symlink_created = False

    app = Shetab(
        static_mounts=[StaticMount(url_prefix="/static", directory=str(pub_dir))],
        auto_discover=False,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        assert (await client.get("/static/ok.txt")).status_code == 200
        assert (await client.get("/static/../secret.txt")).status_code == 404
        assert (await client.get("/static/%2e%2e/secret.txt")).status_code == 404
        assert (await client.get("/static/..%5csecret.txt")).status_code == 404
        if symlink_created:
            assert (await client.get("/static/escape.txt")).status_code == 404


def test_head_rejects_body_and_static_mount_validation() -> None:
    @HEAD("/bad")
    async def bad_head(payload: dict[str, str]) -> HTML:
        del payload
        return HTML("<p>bad</p>")

    with pytest.raises(RouteValidationError):
        Shetab(routes=[bad_head], auto_discover=False)

    with pytest.raises(ConfigurationError):
        StaticMount(url_prefix="no-slash", directory="public")

    with pytest.raises(ConfigurationError):
        StaticMount(url_prefix="/static", directory="   ")


async def test_aot_build_with_static_mount_and_head_is_portable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_name = "aot_static_pkg"
    pkg = tmp_path / pkg_name
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    assets = tmp_path / "public_assets"
    assets.mkdir()
    (assets / "hello.txt").write_text("hello static", encoding="utf-8")

    (pkg / "app.py").write_text(
        """from __future__ import annotations

from shetabpy import GET, Shetab, StaticMount


@GET("/api/info")
async def info() -> dict[str, str]:
    return {"name": "aot"}


app = Shetab(
    static_mounts=[StaticMount(url_prefix="/assets", directory="public_assets")],
)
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

    compiled_src = result.compiled_app_path.read_text(encoding="utf-8")
    assert not re.search(r"(?:[A-Za-z]:[/\\]|/Users/|/home/)", compiled_src)

    spec = importlib.util.spec_from_file_location("aot_static_compiled", result.compiled_app_path)
    assert spec is not None and spec.loader is not None
    compiled_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(compiled_mod)
    compiled_app = compiled_mod.app
    assert isinstance(compiled_app, Shetab)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=compiled_app),
        base_url="http://testserver",
    ) as client:
        r_info = await client.get("/api/info")
        assert r_info.json() == {"name": "aot"}

        r_info_head = await client.head("/api/info")
        assert r_info_head.status_code == 200
        assert r_info_head.content == b""

        r_asset = await client.get("/assets/hello.txt")
        assert r_asset.status_code == 200
        assert r_asset.text == "hello static"
