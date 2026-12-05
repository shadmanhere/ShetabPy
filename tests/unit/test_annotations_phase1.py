"""Unit and integration tests for Phase 1 annotations: @Version, Query(alias=), OpenAPI extras."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Annotated, cast

import httpx
import pytest
from pydantic import BaseModel

from shetabpy import (
    GET,
    Controller,
    DuplicateRouteError,
    ErrorResponse,
    Query,
    ResponseSpec,
    Router,
    RouteRegistry,
    RouteValidationError,
    Shetab,
    Version,
)
from shetabpy.cli.main import main
from shetabpy.core.compiler import build_compiled_artifacts, build_registry
from shetabpy.typescript import generate_openapi_schema, render_typescript_definitions


class ItemOut(BaseModel):
    id: int
    name: str


class ConflictOut(BaseModel):
    reason: str


class HiddenOnlyOut(BaseModel):
    secret: str


class _NonSerializableType:
    pass


def test_version_decorator_stacking_normalization_and_validation() -> None:
    @Version(1)
    @Controller("/items")
    class V1Items:
        @GET("/")
        async def list_items(self) -> list[ItemOut]:
            return []

        @GET("/special", version="V2")
        async def special(self) -> ItemOut:
            return ItemOut(id=1, name="special")

    @Controller("/orders")
    @Version("/v1.5/")
    class V15Orders:
        @Version("beta")
        @GET("/{order_id}")
        async def get_order(self, order_id: int) -> ItemOut:
            return ItemOut(id=order_id, name="beta")

    @GET("/legacy", version=3)
    async def legacy() -> ItemOut:
        return ItemOut(id=3, name="legacy")

    registry = RouteRegistry()
    registry.add_controller(V1Items)
    registry.add_controller(V15Orders)
    registry.add_function(legacy)
    routes = {r.name: r for r in registry.freeze()}

    assert routes["list_items"].normalized_path == "/v1/items"
    assert routes["list_items"].version == "v1"
    assert routes["special"].normalized_path == "/v2/items/special"
    assert routes["special"].version == "v2"
    assert routes["get_order"].normalized_path == "/beta/orders/{order_id}"
    assert routes["get_order"].version == "beta"
    assert routes["legacy"].normalized_path == "/v3/legacy"
    assert routes["legacy"].version == "v3"

    for bad_ver in ("", "   ", "/", "v1/v2", "../v1", True):
        with pytest.raises(RouteValidationError):
            Version(cast("str", bad_ver))

    with pytest.raises(RouteValidationError, match="Conflicting API versions"):

        @Version("v2")
        @GET("/conflict", version="v1")
        async def conflicting_fn() -> ItemOut:
            return ItemOut(id=1, name="x")

        r_bad = RouteRegistry()
        r_bad.add_function(conflicting_fn)

    with pytest.raises(RouteValidationError, match="Conflicting API versions"):

        @Version("v2")
        @Controller("/conflict", version="v1")
        class ConflictingCtrl:
            @GET("/")
            async def idx(self) -> ItemOut:
                return ItemOut(id=1, name="x")

        r_bad_ctrl = RouteRegistry()
        r_bad_ctrl.add_controller(ConflictingCtrl)


def test_router_version_include_in_schema_and_responses_inheritance() -> None:
    parent = Router(
        prefix="/api",
        version=1,
        include_in_schema=False,
        responses={404: ErrorResponse},
    )
    child = Router(
        prefix="/admin",
        version="v2",
        responses={409: ConflictOut},
    )

    @child.get("/status", include_in_schema=True, responses={404: ConflictOut})
    async def admin_status() -> ItemOut:
        return ItemOut(id=1, name="ok")

    @parent.get("/internal")
    async def internal_ping() -> ItemOut:
        return ItemOut(id=0, name="internal")

    parent.include_router(child)

    registry = RouteRegistry()
    registry.add_router(parent)
    routes = {r.name: r for r in registry.freeze()}

    assert routes["internal_ping"].normalized_path == "/v1/api/internal"
    assert routes["internal_ping"].version == "v1"
    assert routes["internal_ping"].include_in_schema is False
    assert [s.status_code for s in routes["internal_ping"].responses] == [404]

    assert routes["admin_status"].normalized_path == "/v2/api/admin/status"
    assert routes["admin_status"].version == "v2"
    assert routes["admin_status"].include_in_schema is True
    assert [(s.status_code, s.model) for s in routes["admin_status"].responses] == [
        (404, ConflictOut),
        (409, ConflictOut),
    ]


def test_duplicate_versioned_routes_raise_duplicate_route_error() -> None:
    @GET("/items", version="v1")
    async def items_a() -> ItemOut:
        return ItemOut(id=1, name="a")

    @GET("/items", version=1)
    async def items_b() -> ItemOut:
        return ItemOut(id=2, name="b")

    registry = RouteRegistry()
    registry.add_function(items_a)
    with pytest.raises(DuplicateRouteError):
        registry.add_function(items_b)


def test_query_alias_validation_errors() -> None:
    @GET("/bad-empty")
    async def bad_empty(page_size: Annotated[int, Query(alias="   ")] = 10) -> ItemOut:
        del page_size
        return ItemOut(id=1, name="x")

    @GET("/bad-dup")
    async def bad_dup(
        page: int = 1,
        other: Annotated[int, Query(alias="page")] = 2,
    ) -> ItemOut:
        del page, other
        return ItemOut(id=1, name="x")

    @GET("/bad-path/{item_id}")
    async def bad_path(item_id: Annotated[int, Query(alias="item-id")]) -> ItemOut:
        return ItemOut(id=item_id, name="x")

    for fn in (bad_empty, bad_dup, bad_path):
        reg = RouteRegistry()
        with pytest.raises(RouteValidationError):
            reg.add_function(fn)


def test_responses_validation_errors() -> None:
    with pytest.raises(RouteValidationError):
        GET("/bad-code", responses=cast("dict[int, object]", {True: ErrorResponse}))

    with pytest.raises(RouteValidationError):
        GET("/bad-range", responses={99: ErrorResponse})

    with pytest.raises(RouteValidationError):
        GET(
            "/bad-mismatch",
            responses={404: ResponseSpec(status_code=409, model=ConflictOut)},
        )

    with pytest.raises(RouteValidationError):
        GET(
            "/bad-dup",
            responses=[
                ResponseSpec(status_code=404, model=ErrorResponse),
                ResponseSpec(status_code=404, model=ConflictOut),
            ],
        )

    @GET("/bad-model", responses={500: _NonSerializableType})
    async def bad_model_route() -> ItemOut:
        return ItemOut(id=1, name="x")

    reg = RouteRegistry()
    with pytest.raises(RouteValidationError):
        reg.add_function(bad_model_route)


def test_openapi_and_typescript_respect_version_query_alias_include_and_responses() -> None:
    @Controller("/items", version=1, include_in_schema=False, responses={404: ErrorResponse})
    class ItemController:
        @GET(
            "/",
            include_in_schema=True,
            responses={
                409: ResponseSpec(
                    status_code=409,
                    model=ConflictOut,
                    description="Duplicate item conflict",
                )
            },
        )
        async def list_items(
            self,
            page_size: Annotated[int, Query(alias="page-size")] = 20,
        ) -> list[ItemOut]:
            del page_size
            return []

        @GET("/secret")
        async def secret_items(self) -> HiddenOnlyOut:
            return HiddenOnlyOut(secret="hidden")

    registry = RouteRegistry()
    registry.add_controller(ItemController)
    registry.freeze()

    doc = generate_openapi_schema(registry)
    paths = cast("dict[str, dict[str, dict[str, object]]]", doc["paths"])
    assert "/v1/items" in paths
    assert "/v1/items/secret" not in paths

    op = paths["/v1/items"]["get"]
    params = cast("list[dict[str, object]]", op["parameters"])
    assert params[0]["name"] == "page-size"
    assert params[0]["in"] == "query"
    assert params[0]["required"] is False

    op_responses = cast("dict[str, dict[str, object]]", op["responses"])
    assert "404" in op_responses
    assert op_responses["404"]["content"] == {
        "application/json": {"schema": {"$ref": "#/components/schemas/ErrorResponse"}}
    }
    assert op_responses["409"]["description"] == "Duplicate item conflict"
    assert op_responses["409"]["content"] == {
        "application/json": {"schema": {"$ref": "#/components/schemas/ConflictOut"}}
    }

    components = cast("dict[str, dict[str, object]]", doc["components"])
    assert "ErrorResponse" in components["schemas"]
    assert "ConflictOut" in components["schemas"]
    assert "HiddenOnlyOut" not in components["schemas"]

    ts = render_typescript_definitions(registry)
    assert '"GET /v1/items": {' in ts
    assert 'query: { "page-size"?: number };' in ts
    assert "export interface ConflictOut {" in ts
    assert "export interface ErrorResponse {" in ts
    assert "/v1/items/secret" not in ts
    assert "HiddenOnlyOut" not in ts


async def test_in_memory_and_aot_runtime_parity_for_phase1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_name = "phase1_aot_pkg"
    pkg_dir = tmp_path / pkg_name
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "app_routes.py").write_text(
        """from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel

from shetabpy import GET, POST, Controller, ErrorResponse, Query, Version


class SearchOut(BaseModel):
    query_term: str
    page_size: int
    include_archived: bool


@Version(1)
@Controller("/catalog", tags=("catalog",), responses={404: ErrorResponse})
class CatalogController:
    @GET("/search")
    async def search(
        self,
        query_term: Annotated[str, Query(alias="q")],
        page_size: Annotated[int, Query(alias="page-size")] = 25,
        include_archived: Annotated[bool, Query(alias="include-archived")] = False,
    ) -> SearchOut:
        return SearchOut(
            query_term=query_term,
            page_size=page_size,
            include_archived=include_archived,
        )

    @POST("/internal", include_in_schema=False)
    async def internal_sync(self) -> dict[str, bool]:
        return {"synced": True}
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    for name in list(sys.modules):
        if name == pkg_name or name.startswith(f"{pkg_name}."):
            del sys.modules[name]

    # Exercise CLI check, routes --json, and build
    assert main(["check", "--scan", pkg_name]) == 0
    _ = capsys.readouterr()

    assert main(["routes", "--scan", pkg_name, "--json"]) == 0
    routes_json = json.loads(capsys.readouterr().out)
    assert len(routes_json) == 2
    by_path = {entry["path"]: entry for entry in routes_json}
    assert by_path["/v1/catalog/search"]["version"] == "v1"
    assert by_path["/v1/catalog/search"]["include_in_schema"] is True
    assert by_path["/v1/catalog/internal"]["include_in_schema"] is False

    # In-memory app
    in_mem_app = Shetab(scan=[pkg_name], auto_discover=False)
    # Build AOT artifacts
    registry = build_registry(scan=[pkg_name])
    build_res = build_compiled_artifacts(registry, output_dir=Path(".shetab"))
    manifest = json.loads(build_res.manifest_path.read_text(encoding="utf-8"))
    manifest_by_path = {r["path"]: r for r in manifest["routes"]}
    assert manifest_by_path["/v1/catalog/search"]["query_params"] == [
        "q",
        "page-size",
        "include-archived",
    ]
    assert manifest_by_path["/v1/catalog/search"]["version"] == "v1"
    assert manifest_by_path["/v1/catalog/search"]["responses"] == [404]
    assert manifest_by_path["/v1/catalog/internal"]["include_in_schema"] is False

    spec = importlib.util.spec_from_file_location(
        "phase1_compiled_app", build_res.compiled_app_path
    )
    assert spec is not None and spec.loader is not None
    compiled_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(compiled_mod)
    aot_app = compiled_mod.app
    assert isinstance(aot_app, Shetab)

    for label, target_app in (("in_memory", in_mem_app), ("aot", aot_app)):
        transport = httpx.ASGITransport(app=target_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            ok_resp = await client.get(
                "/v1/catalog/search?q=widgets&page-size=50&include-archived=true"
            )
            assert ok_resp.status_code == 200, label
            assert ok_resp.json() == {
                "query_term": "widgets",
                "page_size": 50,
                "include_archived": True,
            }

            missing_resp = await client.get("/v1/catalog/search")
            assert missing_resp.status_code == 422, label
            err_body = missing_resp.json()
            assert err_body["error"]["errors"][0]["loc"] == ["query", "q"]

            bad_type_resp = await client.get("/v1/catalog/search?q=widgets&page-size=abc")
            assert bad_type_resp.status_code == 422, label
            bad_err = bad_type_resp.json()
            assert bad_err["error"]["errors"][0]["loc"] == ["query", "page-size"]

            # Hidden from schema, still routable at runtime
            hidden_resp = await client.post("/v1/catalog/internal")
            assert hidden_resp.status_code == 200, label
            assert hidden_resp.json() == {"synced": True}
