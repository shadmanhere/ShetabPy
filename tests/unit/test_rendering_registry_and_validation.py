"""Unit tests for per-route render configuration, validation, and RenderRegistry."""

from __future__ import annotations

from typing import cast

import pytest

from shetabpy import (
    GET,
    HTML,
    Controller,
    RedirectResponse,
    RenderingConfig,
    RenderMode,
    RenderRegistry,
    Router,
    RouteRegistry,
    SafeHTML,
    send_html_bytes,
)
from shetabpy.core.asgi import HTTPScope, Receive, Send
from shetabpy.exceptions import ConfigurationError, RouteValidationError
from shetabpy.routing.decorators import get_route_metadata
from shetabpy.typescript import generate_openapi_schema, render_typescript_definitions


def test_route_decorators_and_router_attach_render_metadata() -> None:
    @GET("/page", render="python")
    async def page() -> HTML:
        return HTML("<h1>Hi</h1>")

    router = Router(prefix="/web")

    @router.get("/about", render="template")
    async def about() -> object:
        return {"ok": True}

    @Controller("/portal")
    class PortalController:
        @GET("/dash", render="react")
        async def dash(self) -> object:
            return {}

    assert get_route_metadata(page)[0].render == "python"
    assert get_route_metadata(about)[0].render == "template"
    assert get_route_metadata(PortalController.dash)[0].render == "react"

    registry = RouteRegistry()
    registry.add_function(page)
    registry.add_router(router)
    registry.add_controller(PortalController)
    routes = registry.freeze()

    modes = {r.normalized_path: r.render_mode for r in routes}
    assert modes == {
        "/page": "python",
        "/portal/dash": "react",
        "/web/about": "template",
    }


def test_invalid_render_mode_raises_validation_or_config_error() -> None:
    with pytest.raises(RouteValidationError, match="Invalid render mode"):
        GET("/bad", render=cast("RenderMode", "invalid"))

    with pytest.raises(ConfigurationError, match="Invalid default render mode"):
        RenderingConfig(default_mode=cast("RenderMode", "invalid"))


def test_python_render_mode_validates_return_annotations() -> None:
    @GET("/bad-str", render="python")
    async def bad_str() -> str:
        return "<h1>raw</h1>"

    @GET("/bad-dict", render="python")
    async def bad_dict() -> dict[str, str]:
        return {"a": "b"}

    @GET("/good-union", render="python")
    async def good_union(flag: bool = False) -> HTML | RedirectResponse:
        if flag:
            return RedirectResponse("/other")
        return HTML("<h1>ok</h1>")

    @GET("/good-safe", render="python")
    async def good_safe() -> SafeHTML:
        return SafeHTML("<p>ok</p>")

    reg_bad_1 = RouteRegistry()
    with pytest.raises(RouteValidationError, match="render='python'"):
        reg_bad_1.add_function(bad_str)

    reg_bad_2 = RouteRegistry()
    with pytest.raises(RouteValidationError, match="render='python'"):
        reg_bad_2.add_function(bad_dict)

    reg_ok = RouteRegistry()
    reg_ok.add_function(good_union)
    reg_ok.add_function(good_safe)
    assert len(reg_ok.freeze()) == 2


def test_render_registry_isolation_and_custom_engine() -> None:
    class CustomTemplateEngine:
        mode: RenderMode = "template"

        async def render(
            self,
            value: object,
            *,
            scope: HTTPScope,
            receive: Receive,
            send: Send,
            status_code: int,
        ) -> None:
            del scope, receive
            await send_html_bytes(send, status_code, f"<p>{value}</p>".encode())

    reg_a = RenderRegistry()
    reg_b = RenderRegistry()
    reg_a.register("template", CustomTemplateEngine())

    assert reg_a.has("python")
    assert reg_a.has("template")
    assert not reg_b.has("template")
    assert reg_a.registered_modes() == ("python", "template")

    with pytest.raises(ConfigurationError, match="No RenderEngine is registered"):
        reg_b.require("template")


def test_openapi_and_typescript_handle_html_and_json_routes() -> None:
    @GET("/home", render="python")
    async def home() -> SafeHTML:
        return SafeHTML("<h1>Home</h1>")

    @GET("/api/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    registry = RouteRegistry()
    registry.add_function(home)
    registry.add_function(ping)
    registry.freeze()

    openapi = generate_openapi_schema(registry)
    paths = cast("dict[str, dict[str, dict[str, object]]]", openapi["paths"])
    home_responses = cast("dict[str, dict[str, object]]", paths["/home"]["get"]["responses"])
    assert "text/html" in cast("dict[str, object]", home_responses["200"]["content"])

    ts_source = render_typescript_definitions(registry)
    assert "GET /api/ping" in ts_source
    assert "GET /home" not in ts_source

    html_only = RouteRegistry()
    html_only.add_function(home)
    html_only.freeze()
    ts_html_only = render_typescript_definitions(html_only)
    assert "ApiRoutes" not in ts_html_only
