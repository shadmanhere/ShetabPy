"""Unit tests for static OpenAPI 3.1.0 JSON schema generation."""

from __future__ import annotations

import json
from typing import Annotated, cast

from pydantic import BaseModel

from shetabpy import GET, POST, Cookie, Form, Header, RedirectResponse, RouteRegistry
from shetabpy.typescript import generate_openapi_schema, render_openapi_json


class TagItem(BaseModel):
    label: str


class CreateOrder(BaseModel):
    title: str
    tags: list[TagItem]


class OrderOut(BaseModel):
    id: int
    title: str


class LoginForm(BaseModel):
    username: str


def test_generate_openapi_31_schema_and_components() -> None:
    @GET("/orders/{order_id}", tags=("orders",), summary="Fetch an order")
    async def get_order(
        order_id: int,
        x_trace: Annotated[str, Header()],
        session: Annotated[str | None, Cookie()] = None,
        verbose: bool = False,
    ) -> OrderOut:
        del order_id, x_trace, session, verbose
        raise NotImplementedError

    @POST("/orders", status_code=201, tags=("orders",))
    async def create_order(body: CreateOrder) -> OrderOut:
        del body
        raise NotImplementedError

    @POST("/login")
    async def login(data: Annotated[LoginForm, Form()]) -> RedirectResponse:
        del data
        return RedirectResponse("/orders/1")

    registry = RouteRegistry()
    registry.add_function(get_order)
    registry.add_function(create_order)
    registry.add_function(login)
    registry.freeze()

    doc = generate_openapi_schema(registry, title="Orders API", version="1.2.0")
    assert doc["openapi"] == "3.1.0"
    assert doc["info"] == {"title": "Orders API", "version": "1.2.0"}

    paths = cast("dict[str, dict[str, dict[str, object]]]", doc["paths"])
    get_op = paths["/orders/{order_id}"]["get"]
    params = cast("list[dict[str, object]]", get_op["parameters"])
    param_locations = {(p["name"], p["in"], p["required"]) for p in params}
    assert ("order_id", "path", True) in param_locations
    assert ("x-trace", "header", True) in param_locations
    assert ("session", "cookie", False) in param_locations
    assert ("verbose", "query", False) in param_locations

    post_op = paths["/orders"]["post"]
    req_body = cast("dict[str, object]", post_op["requestBody"])
    assert "application/json" in cast("dict[str, object]", req_body["content"])
    post_responses = cast("dict[str, dict[str, object]]", post_op["responses"])
    assert "201" in post_responses
    assert "400" in post_responses
    assert "422" in post_responses
    assert post_responses["422"]["content"] == {
        "application/json": {"schema": {"$ref": "#/components/schemas/ErrorResponse"}}
    }
    assert post_responses["400"]["content"] == {
        "application/json": {"schema": {"$ref": "#/components/schemas/ErrorResponse"}}
    }

    login_op = paths["/login"]["post"]
    login_body = cast("dict[str, object]", login_op["requestBody"])
    assert "application/x-www-form-urlencoded" in cast("dict[str, object]", login_body["content"])
    login_responses = cast("dict[str, dict[str, object]]", login_op["responses"])
    assert "RedirectResponse" in str(login_responses["200"]["description"])

    components = cast("dict[str, dict[str, object]]", doc["components"])
    assert "TagItem" in components["schemas"]
    assert "ErrorResponse" in components["schemas"]
    assert "ErrorDetail" in components["schemas"]
    assert "FieldError" in components["schemas"]

    rendered = render_openapi_json(registry)
    assert json.loads(rendered)["openapi"] == "3.1.0"
