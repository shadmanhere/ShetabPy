"""Unit tests for metadata-only route decorators, @Controller, and Router."""

from __future__ import annotations

import pytest

from shetabpy import (
    DELETE,
    GET,
    PATCH,
    POST,
    PUT,
    Controller,
    Router,
    RouteRegistry,
    RouteValidationError,
    Shetab,
    route,
)
from shetabpy.routing import get_controller_metadata, get_route_metadata


def test_decorators_attach_metadata_without_global_state() -> None:
    @GET("/items", status_code=200, tags=("items",))
    def list_items() -> list[str]:
        return ["a", "b"]

    # Calling the decorated function directly behaves identically to normal Python.
    assert list_items() == ["a", "b"]

    metas = get_route_metadata(list_items)
    assert len(metas) == 1
    assert metas[0].method == "GET"
    assert metas[0].path == "/items"
    assert metas[0].tags == ("items",)

    # Unrelated Shetab instances do not magically receive decorators from other scopes.
    empty_app = Shetab(auto_discover=False)
    assert empty_app.routes == ()


def test_all_http_method_decorators_and_stacking() -> None:
    @GET("/a")
    @POST("/b", status_code=201)
    def multi() -> dict[str, bool]:
        return {"ok": True}

    @PUT("/c")
    def put_ep() -> None:
        return None

    @PATCH("/d")
    def patch_ep() -> None:
        return None

    @DELETE("/e", status_code=204)
    def del_ep() -> None:
        return None

    assert [m.method for m in get_route_metadata(multi)] == ["GET", "POST"]
    assert get_route_metadata(put_ep)[0].method == "PUT"
    assert get_route_metadata(patch_ep)[0].method == "PATCH"
    assert get_route_metadata(del_ep)[0].method == "DELETE"


def test_invalid_http_method_and_status_code_rejected() -> None:
    with pytest.raises(RouteValidationError, match="Invalid HTTP method"):
        route("TRACE", "/trace")

    with pytest.raises(RouteValidationError, match="Invalid HTTP status_code"):
        GET("/bad", status_code=99)


def test_controller_and_router_prefix_tag_merging() -> None:
    @Controller("/users", tags=("users",))
    class UsersCtrl:
        @GET("/{user_id}", tags=("read",))
        async def get_user(self, user_id: int) -> dict[str, int]:
            return {"id": user_id}

    ctrl_meta = get_controller_metadata(UsersCtrl)
    assert ctrl_meta is not None
    assert ctrl_meta.prefix == "/users"

    api_router = Router(prefix="/api", tags=("api",))
    v1_router = Router(prefix="/v1", tags=("v1",))

    @v1_router.get("/health", tags=("ops",))
    def health() -> dict[str, str]:
        return {"status": "ok"}

    api_router.include_router(v1_router)

    registry = RouteRegistry()
    registry.add_controller(UsersCtrl)
    registry.add_router(api_router)
    routes = registry.freeze()

    assert [(r.method, r.normalized_path, r.tags) for r in routes] == [
        ("GET", "/api/v1/health", ("api", "v1", "ops")),
        ("GET", "/users/{user_id}", ("users", "read")),
    ]
