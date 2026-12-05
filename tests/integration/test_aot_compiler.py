"""Integration tests for Phase 2 AOT compilation, codegen, and runtime dispatch."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import httpx
import pytest

from shetabpy import Shetab
from shetabpy.core.compiler import build_compiled_artifacts, build_registry


def _write_sample_package(root: Path, pkg_name: str) -> None:
    pkg = root / pkg_name
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "routes.py").write_text(
        """from __future__ import annotations

from pydantic import BaseModel

from shetabpy import GET, POST, Controller, Router


class ItemIn(BaseModel):
    name: str
    qty: int


class ItemOut(BaseModel):
    id: int
    name: str
    qty: int


@GET("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@GET("/sync-info")
def sync_info(verbose: bool = False) -> dict[str, bool]:
    return {"verbose": verbose}


@Controller("/items", tags=("items",))
class ItemController:
    @GET("/{item_id}")
    async def get_item(self, item_id: int, tag: str | None = None) -> dict[str, object]:
        return {"id": item_id, "tag": tag}

    @POST("/", status_code=201)
    async def create_item(self, data: ItemIn) -> ItemOut:
        return ItemOut(id=7, name=data.name, qty=data.qty)


extra_router = Router(prefix="/extra")


@extra_router.get("/ping")
async def ping() -> dict[str, str]:
    return {"pong": "yes"}
""",
        encoding="utf-8",
    )


async def test_aot_build_generates_portable_compiled_app_and_serves_requests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_name = "aot_sample_pkg"
    _write_sample_package(tmp_path, pkg_name)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    for name in list(sys.modules):
        if name == pkg_name or name.startswith(f"{pkg_name}."):
            del sys.modules[name]

    registry = build_registry(scan=[pkg_name])
    build_res = build_compiled_artifacts(registry, output_dir=Path(".shetab"))

    assert build_res.route_count == 5
    compiled_text = build_res.compiled_app_path.read_text(encoding="utf-8")
    manifest_text = build_res.manifest_path.read_text(encoding="utf-8")

    # Rule 17: generated files must contain zero absolute developer-machine paths.
    abs_path_pattern = re.compile(r"(?:[A-Za-z]:[/\\]|/Users/|/home/)")
    assert not abs_path_pattern.search(compiled_text)
    assert not abs_path_pattern.search(manifest_text)

    manifest = json.loads(manifest_text)
    assert manifest["route_count"] == 5
    assert manifest["routes"][0]["source_file"] == f"{pkg_name}/routes.py"

    # Load generated .shetab/compiled_app.py directly and exercise ASGI endpoints.
    spec = importlib.util.spec_from_file_location(
        "generated_compiled_app",
        build_res.compiled_app_path,
    )
    assert spec is not None
    assert spec.loader is not None
    compiled_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(compiled_mod)

    compiled_app = compiled_mod.app
    assert isinstance(compiled_app, Shetab)

    transport = httpx.ASGITransport(app=compiled_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_health = await client.get("/health")
        r_sync = await client.get("/sync-info?verbose=true")
        r_item = await client.get("/items/42?tag=alpha")
        r_post = await client.post("/items", json={"name": "Widget", "qty": 3})
        r_ping = await client.get("/extra/ping")
        r_bad_path = await client.get("/items/not-an-int")
        r_bad_body = await client.post("/items", json={"name": "Widget", "qty": "bad"})
        r_405 = await client.delete("/items/42")
        r_404 = await client.get("/does-not-exist")

    assert r_health.status_code == 200
    assert r_health.json() == {"status": "ok"}

    assert r_sync.status_code == 200
    assert r_sync.json() == {"verbose": True}

    assert r_item.status_code == 200
    assert r_item.json() == {"id": 42, "tag": "alpha"}

    assert r_post.status_code == 201
    assert r_post.json() == {"id": 7, "name": "Widget", "qty": 3}

    assert r_ping.status_code == 200
    assert r_ping.json() == {"pong": "yes"}

    assert r_bad_path.status_code == 422
    assert r_bad_path.json()["error"]["errors"][0]["loc"] == ["path", "item_id"]
    assert r_bad_body.status_code == 422
    assert r_bad_body.json()["error"]["errors"][0]["loc"] == ["body", "qty"]

    assert r_405.status_code == 405
    assert r_405.headers["allow"] == "GET"

    assert r_404.status_code == 404


async def test_in_memory_compiled_shetab_app_and_payload_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_name = "inmem_sample_pkg"
    _write_sample_package(tmp_path, pkg_name)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    for name in list(sys.modules):
        if name == pkg_name or name.startswith(f"{pkg_name}."):
            del sys.modules[name]

    from shetabpy import ShetabConfig

    app = Shetab(
        config=ShetabConfig(max_request_body_bytes=16),
        scan=[pkg_name],
    )
    assert len(app.routes) == 5

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        ok = await client.get("/health")
        too_large = await client.post("/items", json={"name": "VeryLongItemName", "qty": 1})

    assert ok.status_code == 200
    assert too_large.status_code == 413
