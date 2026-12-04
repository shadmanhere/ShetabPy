"""Unit tests for path normalization, matching, 405 handling, and duplicates."""

from __future__ import annotations

import pytest

from shetabpy import (
    GET,
    POST,
    DuplicateRouteError,
    RouteRegistry,
    RouteValidationError,
)
from shetabpy.routing import (
    RouteMatcher,
    join_paths,
    normalize_path,
    structural_path_key,
)


def test_path_normalization_and_structural_keys() -> None:
    assert normalize_path("/") == "/"
    assert normalize_path("/users/") == "/users"
    assert normalize_path("//users///{user_id}/") == "/users/{user_id}"
    assert join_paths("/api/", "/users/") == "/api/users"
    assert join_paths("/api", "/") == "/api"
    assert structural_path_key("/users/{user_id}/posts/{post_id}") == "/users/{}/posts/{}"


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "users",
        "/users/{}",
        "/users/{not-valid}",
        "/users/pre-{id}",
        "/users/{id}/posts/{id}",
    ],
)
def test_invalid_paths_rejected(bad_path: str) -> None:
    with pytest.raises(RouteValidationError):
        normalize_path(bad_path)


def test_two_tier_matcher_static_and_trie_with_405() -> None:
    matcher: RouteMatcher[str] = RouteMatcher()
    matcher.add("GET", "/users/me", "static_me")
    matcher.add("GET", "/users/{user_id}", "get_user")
    matcher.add("POST", "/users/{user_id}", "post_user")

    res_me = matcher.match("GET", "/users/me")
    assert res_me.status == "matched"
    assert res_me.target == "static_me"
    assert res_me.path_params == {}

    # /users/me on POST falls through static GET into parameterized trie POST.
    res_me_post = matcher.match("POST", "/users/me")
    assert res_me_post.status == "matched"
    assert res_me_post.target == "post_user"
    assert res_me_post.path_params == {"user_id": "me"}

    res_dyn = matcher.match("GET", "/users/42")
    assert res_dyn.status == "matched"
    assert res_dyn.target == "get_user"
    assert res_dyn.path_params == {"user_id": "42"}

    res_405 = matcher.match("DELETE", "/users/42")
    assert res_405.status == "method_not_allowed"
    assert res_405.allowed_methods == ("GET", "POST")

    res_404 = matcher.match("GET", "/unknown/path")
    assert res_404.status == "not_found"


def test_duplicate_structural_routes_rejected() -> None:
    @GET("/users/{id}")
    async def first(id: int) -> dict[str, int]:
        return {"id": id}

    @GET("/users/{user_id}")
    async def second(user_id: int) -> dict[str, int]:
        return {"id": user_id}

    registry = RouteRegistry()
    registry.add_function(first)
    with pytest.raises(DuplicateRouteError, match="Duplicate route"):
        registry.add_function(second)


def test_different_methods_same_path_allowed() -> None:
    @GET("/users")
    async def list_u() -> list[str]:
        return []

    @POST("/users", status_code=201)
    async def create_u() -> dict[str, str]:
        return {"ok": "yes"}

    registry = RouteRegistry()
    registry.add_function(list_u)
    registry.add_function(create_u)
    assert len(registry.freeze()) == 2
