"""Unit tests for build-time route signature and annotation validation."""

from __future__ import annotations

from collections.abc import Callable
from typing import cast

import pytest
from pydantic import BaseModel

from shetabpy import GET, POST, Controller, RouteRegistry, RouteValidationError


class ItemIn(BaseModel):
    title: str


class OtherBody(BaseModel):
    count: int


class CustomUnserializable:
    pass


def test_missing_parameter_annotation_rejected() -> None:
    @GET("/items/{item_id}")
    async def bad(item_id) -> dict[str, object]:  # type: ignore[no-untyped-def]
        return {"id": item_id}

    registry = RouteRegistry()
    with pytest.raises(RouteValidationError, match="missing a type annotation"):
        registry.add_function(cast("Callable[..., object]", bad))


def test_missing_path_parameter_in_signature_rejected() -> None:
    @GET("/items/{item_id}")
    async def missing_param() -> dict[str, str]:
        return {}

    registry = RouteRegistry()
    with pytest.raises(RouteValidationError, match="item_id"):
        registry.add_function(missing_param)


def test_unsupported_path_and_query_parameter_types_rejected() -> None:
    @GET("/items/{item_id}")
    async def bad_path_type(item_id: list[int]) -> dict[str, object]:
        return {"id": item_id}

    @GET("/search")
    async def bad_query_type(filters: dict[str, str]) -> dict[str, object]:
        return {"filters": filters}

    registry = RouteRegistry()
    with pytest.raises(RouteValidationError, match="unsupported type"):
        registry.add_function(bad_path_type)
    with pytest.raises(RouteValidationError, match="unsupported type"):
        registry.add_function(bad_query_type)


def test_body_on_get_and_multiple_bodies_rejected() -> None:
    @GET("/items")
    async def get_with_body(data: ItemIn) -> dict[str, str]:
        return {"title": data.title}

    @POST("/items")
    async def two_bodies(a: ItemIn, b: OtherBody) -> dict[str, int]:
        return {"count": b.count}

    registry = RouteRegistry()
    with pytest.raises(RouteValidationError, match="cannot declare a request body"):
        registry.add_function(get_with_body)
    with pytest.raises(RouteValidationError, match="multiple request body"):
        registry.add_function(two_bodies)


def test_variadic_parameters_and_invalid_return_type_rejected() -> None:
    @GET("/var")
    async def with_kwargs(**kwargs: str) -> dict[str, str]:
        return kwargs

    @GET("/bad-ret")
    async def bad_ret() -> CustomUnserializable:
        return CustomUnserializable()

    registry = RouteRegistry()
    with pytest.raises(RouteValidationError, match="variadic"):
        registry.add_function(with_kwargs)
    with pytest.raises(RouteValidationError, match="Invalid return type"):
        registry.add_function(bad_ret)


def test_controller_with_required_init_args_rejected() -> None:
    @Controller("/broken")
    class NeedsDI:
        def __init__(self, dep: str) -> None:
            self.dep = dep

        @GET("/")
        async def index(self) -> dict[str, str]:
            return {"dep": self.dep}

    registry = RouteRegistry()
    with pytest.raises(RouteValidationError, match="zero-arg constructors"):
        registry.add_controller(NeedsDI)
