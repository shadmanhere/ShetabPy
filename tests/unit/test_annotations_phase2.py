"""Unit and integration tests for Phase 2 annotations: @Authorize, @Public, @UseMiddleware."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import cast

import httpx
import pytest

from shetabpy import (
    GET,
    HTML,
    POST,
    AuthIdentity,
    Authorize,
    Controller,
    HTTPHandler,
    HTTPScope,
    JSONResponse,
    Middleware,
    Public,
    Request,
    Router,
    RouteRegistry,
    RouteValidationError,
    Shetab,
    UseMiddleware,
    auth_middleware,
)
from shetabpy.core.asgi import Receive, Send
from shetabpy.core.compiler import build_application_bundle, build_compiled_artifacts
from shetabpy.core.metadata import AuthMetadata
from shetabpy.http import middleware as mw_module
from shetabpy.typescript import generate_openapi_schema


class _HeaderAuthBackend:
    async def authenticate(self, request: Request) -> AuthIdentity | None:
        raw = request.headers.get("authorization")
        if not raw or not raw.startswith("Bearer "):
            return None
        token = raw.removeprefix("Bearer ").strip()
        if token == "alice":
            return AuthIdentity(subject="alice", scopes=frozenset({"items:read"}))
        if token == "admin":
            return AuthIdentity(
                subject="admin",
                scopes=frozenset({"items:read", "items:write", "admin"}),
            )
        return None


def _make_trace_mw(tag: str, trace: list[str]) -> Middleware:
    def wrapper(next_handler: HTTPHandler) -> HTTPHandler:
        async def middleware(scope: HTTPScope, receive: Receive, send: Send) -> None:
            trace.append(f"{tag}:before")
            await next_handler(scope, receive, send)
            trace.append(f"{tag}:after")

        return middleware

    return wrapper


def _short_circuit_mw(next_handler: HTTPHandler) -> HTTPHandler:
    del next_handler

    async def middleware(scope: HTTPScope, receive: Receive, send: Send) -> None:
        resp = JSONResponse({"intercepted": True}, status_code=202)
        await resp(scope, receive, send)

    return middleware


def test_authorize_public_and_use_middleware_validation_and_stacking() -> None:
    @Authorize
    @GET("/bare")
    async def bare_auth() -> dict[str, bool]:
        return {"ok": True}

    @GET("/stacked")
    @Authorize(["read"])
    @Authorize(scopes=("write", "read"), www_authenticate="Basic")
    async def stacked_auth() -> dict[str, bool]:
        return {"ok": True}

    @Public()
    @GET("/open")
    async def open_route() -> dict[str, bool]:
        return {"ok": True}

    registry = RouteRegistry()
    registry.add_function(bare_auth)
    registry.add_function(stacked_auth)
    registry.add_function(open_route)
    routes = {r.name: r for r in registry.freeze()}

    assert routes["bare_auth"].auth == AuthMetadata(scopes=(), www_authenticate="Bearer")
    assert routes["stacked_auth"].auth == AuthMetadata(
        scopes=("read", "write"),
        www_authenticate="Basic",
    )
    assert routes["open_route"].is_public is True
    assert routes["open_route"].auth is None

    # Conflict on same handler
    @Authorize
    @Public
    @GET("/conflict")
    async def conflict_fn() -> dict[str, bool]:
        return {"ok": True}

    bad_reg = RouteRegistry()
    with pytest.raises(RouteValidationError, match="both @Authorize and @Public"):
        bad_reg.add_function(conflict_fn)

    # Conflict on same controller
    @Authorize
    @Public
    @Controller("/bad-ctrl")
    class BadCtrl:
        @GET("/")
        async def idx(self) -> dict[str, bool]:
            return {"ok": True}

    bad_ctrl_reg = RouteRegistry()
    with pytest.raises(RouteValidationError, match="both @Authorize and @Public"):
        bad_ctrl_reg.add_controller(BadCtrl)

    # Conflict on Router
    with pytest.raises(RouteValidationError):
        Router("/bad", auth=AuthMetadata(), public=True)

    # Invalid scopes / www_authenticate / UseMiddleware
    with pytest.raises(RouteValidationError):
        Authorize(scopes=["   "])
    with pytest.raises(RouteValidationError):
        Authorize(cast("list[str]", "read"))
    with pytest.raises(RouteValidationError):
        Authorize(["a"], scopes=["b"])
    with pytest.raises(RouteValidationError):
        Authorize(www_authenticate="Bearer\r\nEvil: 1")
    with pytest.raises(RouteValidationError):
        UseMiddleware()
    with pytest.raises(RouteValidationError):
        UseMiddleware(cast("Middleware", 123))
    with pytest.raises(RouteValidationError):
        GET("/bad-mw", middlewares=cast("tuple[Middleware, ...]", ("not-callable",)))


async def test_authorize_public_precedence_html_errors_and_default_deny() -> None:
    calls: list[str] = []

    @Authorize(scopes=("items:read",))
    @Controller("/items")
    class ItemController:
        @GET("/")
        async def list_items(self) -> dict[str, str]:
            calls.append("list_items")
            return {"items": "ok"}

        @POST("/", status_code=201)
        @Authorize(scopes=("items:write",))
        async def create_item(self) -> dict[str, bool]:
            calls.append("create_item")
            return {"created": True}

        @Public
        @GET("/public-info")
        async def public_info(self) -> dict[str, bool]:
            calls.append("public_info")
            return {"public": True}

        @GET("/page", render="python")
        async def html_page(self) -> HTML:
            calls.append("html_page")
            return HTML("<p>secret</p>")

    app = Shetab(
        controllers=[ItemController],
        middlewares=[auth_middleware(_HeaderAuthBackend())],
        auto_discover=False,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # @Public overrides controller @Authorize
        r_pub = await client.get("/items/public-info")
        assert r_pub.status_code == 200
        assert r_pub.json() == {"public": True}

        # Unauthenticated JSON -> 401 with WWW-Authenticate, handler NOT invoked
        r_401 = await client.get("/items")
        assert r_401.status_code == 401
        assert r_401.headers["www-authenticate"] == "Bearer"
        assert "list_items" not in calls

        # Unauthenticated HTML -> 401 HTML error page
        r_html_401 = await client.get("/items/page")
        assert r_html_401.status_code == 401
        assert r_html_401.headers["content-type"].startswith("text/html")

        # Insufficient merged scope (controller items:read + method items:write) -> 403
        r_403 = await client.post("/items", headers={"Authorization": "Bearer alice"})
        assert r_403.status_code == 403
        assert "items:write" in r_403.json()["error"]["message"]
        assert "create_item" not in calls

        # Admin has both items:read & items:write -> 201
        r_201 = await client.post("/items", headers={"Authorization": "Bearer admin"})
        assert r_201.status_code == 201
        assert r_201.json() == {"created": True}

    # require_auth_by_default=True protects unannotated routes unless @Public
    @GET("/protected")
    async def default_protected() -> dict[str, bool]:
        return {"ok": True}

    @Public
    @GET("/health")
    async def default_public() -> dict[str, bool]:
        return {"ok": True}

    secure_app = Shetab(
        routes=[default_protected, default_public],
        middlewares=[auth_middleware(_HeaderAuthBackend())],
        require_auth_by_default=True,
        auto_discover=False,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=secure_app),
        base_url="http://testserver",
    ) as client:
        assert (await client.get("/health")).status_code == 200
        assert (await client.get("/protected")).status_code == 401
        assert (
            await client.get("/protected", headers={"Authorization": "Bearer alice"})
        ).status_code == 200


async def test_use_middleware_ordering_short_circuit_and_precomposition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace: list[str] = []

    @UseMiddleware(_make_trace_mw("ctrl1", trace), _make_trace_mw("ctrl2", trace))
    @Controller("/mw")
    class MwController:
        @UseMiddleware(_make_trace_mw("route1", trace))
        @UseMiddleware(_make_trace_mw("route2", trace))
        @GET("/ordered", middlewares=[_make_trace_mw("kw", trace)])
        async def ordered(self) -> dict[str, bool]:
            trace.append("handler")
            return {"ok": True}

        @UseMiddleware(_short_circuit_mw)
        @GET("/short")
        async def short(self) -> dict[str, bool]:
            trace.append("never")
            return {"ok": False}

    router = Router("/r", middlewares=[_make_trace_mw("router", trace)])

    @UseMiddleware(_make_trace_mw("r_route", trace))
    @router.get("/ping")
    async def router_ping() -> dict[str, bool]:
        trace.append("r_handler")
        return {"ok": True}

    app = Shetab(
        controllers=[MwController],
        routers=[router],
        middlewares=[_make_trace_mw("app", trace)],
        auto_discover=False,
    )

    # Verify middleware chains are pre-composed at compile time, NOT rebuilt per request
    def forbid_rebuild(*args: object, **kwargs: object) -> object:
        del args, kwargs
        raise AssertionError("build_middleware_chain must not run during requests.")

    monkeypatch.setattr(mw_module, "build_middleware_chain", forbid_rebuild)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.get("/mw/ordered")
        assert resp.status_code == 200
        assert trace == [
            "app:before",
            "ctrl1:before",
            "ctrl2:before",
            "route1:before",
            "route2:before",
            "kw:before",
            "handler",
            "kw:after",
            "route2:after",
            "route1:after",
            "ctrl2:after",
            "ctrl1:after",
            "app:after",
        ]

        trace.clear()
        r_router = await client.get("/r/ping")
        assert r_router.status_code == 200
        assert trace == [
            "app:before",
            "router:before",
            "r_route:before",
            "r_handler",
            "r_route:after",
            "router:after",
            "app:after",
        ]

        trace.clear()
        r_short = await client.get("/mw/short")
        assert r_short.status_code == 202
        assert r_short.json() == {"intercepted": True}
        assert "never" not in trace


def test_openapi_security_schemes_and_per_operation_security() -> None:
    @Authorize(scopes=("orders:read",))
    @Controller("/orders")
    class OrderCtrl:
        @GET("/")
        async def list_orders(self) -> list[dict[str, int]]:
            return []

        @Public
        @GET("/health")
        async def health(self) -> dict[str, str]:
            return {"status": "ok"}

    @Authorize(www_authenticate="Basic")
    @GET("/basic")
    async def basic_only() -> dict[str, bool]:
        return {"ok": True}

    @GET("/implicit")
    async def implicit_route() -> dict[str, bool]:
        return {"ok": True}

    reg = RouteRegistry()
    reg.add_controller(OrderCtrl)
    reg.add_function(basic_only)
    reg.add_function(implicit_route)
    reg.freeze()

    doc_default = generate_openapi_schema(reg)
    paths_def = cast("dict[str, dict[str, dict[str, object]]]", doc_default["paths"])
    assert paths_def["/orders"]["get"]["security"] == [{"bearerAuth": ["orders:read"]}]
    assert "401" in cast("dict[str, object]", paths_def["/orders"]["get"]["responses"])
    assert "403" in cast("dict[str, object]", paths_def["/orders"]["get"]["responses"])
    assert "security" not in paths_def["/orders/health"]["get"]
    assert paths_def["/basic"]["get"]["security"] == [{"basicAuth": []}]
    assert "403" not in cast("dict[str, object]", paths_def["/basic"]["get"]["responses"])
    assert "security" not in paths_def["/implicit"]["get"]

    components = cast("dict[str, dict[str, object]]", doc_default["components"])
    assert components["securitySchemes"] == {
        "basicAuth": {"type": "http", "scheme": "basic"},
        "bearerAuth": {"type": "http", "scheme": "bearer"},
    }

    doc_strict = generate_openapi_schema(reg, require_auth_by_default=True)
    paths_strict = cast("dict[str, dict[str, dict[str, object]]]", doc_strict["paths"])
    assert paths_strict["/implicit"]["get"]["security"] == [{"bearerAuth": []}]
    assert "security" not in paths_strict["/orders/health"]["get"]


async def test_aot_and_in_memory_parity_for_phase2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_name = "phase2_aot_pkg"
    pkg_dir = tmp_path / pkg_name
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "app_mod.py").write_text(
        """from __future__ import annotations

from shetabpy import (
    GET,
    AuthIdentity,
    Authorize,
    Controller,
    HTTPHandler,
    HTTPScope,
    Inject,
    MutableHeaders,
    Public,
    Request,
    Router,
    Scope,
    Service,
    Shetab,
    UseMiddleware,
    auth_middleware,
)
from shetabpy.core.asgi import Receive, Send


class TokenAuth:
    async def authenticate(self, request: Request) -> AuthIdentity | None:
        raw = request.headers.get("authorization")
        if raw == "Bearer reader":
            return AuthIdentity(subject="u1", scopes=frozenset({"read"}))
        if raw == "Bearer writer":
            return AuthIdentity(subject="u2", scopes=frozenset({"read", "write"}))
        return None


def tag_header_mw(label: str):
    def wrapper(next_handler: HTTPHandler) -> HTTPHandler:
        async def middleware(scope: HTTPScope, receive: Receive, send: Send) -> None:
            async def send_tagged(message: dict[str, object]) -> None:
                if message.get("type") == "http.response.start":
                    hdrs = MutableHeaders(message.get("headers", []))  # type: ignore[arg-type]
                    existing = hdrs.get("x-mw-trace")
                    val = f"{existing},{label}" if existing else label
                    hdrs.set("x-mw-trace", val)
                    message = {**message, "headers": hdrs.to_asgi()}
                await send(message)

            await next_handler(scope, receive, send_tagged)

        return middleware

    return wrapper


@Service(scope=Scope.APPLICATION)
class GreetingSvc:
    def hello(self, subject: str) -> str:
        return f"hi:{subject}"


@UseMiddleware(tag_header_mw("ctrl"))
@Authorize(scopes=("read",))
@Controller("/vault")
class VaultController:
    def __init__(self, svc: Inject[GreetingSvc]) -> None:
        self.svc = svc

    @UseMiddleware(tag_header_mw("route"))
    @GET("/secret")
    @Authorize(scopes=("write",))
    async def secret(self) -> dict[str, str]:
        return {"msg": self.svc.hello("vault")}

    @Public
    @GET("/status")
    async def status(self) -> dict[str, str]:
        return {"status": "ok"}


api_router = Router("/extra", middlewares=[tag_header_mw("router")])


@api_router.get("/default-auth")
async def default_auth_route() -> dict[str, bool]:
    return {"protected": True}


app = Shetab(
    middlewares=[auth_middleware(TokenAuth())],
    require_auth_by_default=True,
    auto_discover=True,
)
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    for name in list(sys.modules):
        if name == pkg_name or name.startswith(f"{pkg_name}."):
            del sys.modules[name]

    bundle = build_application_bundle(scan=[pkg_name])
    assert bundle.app_settings is not None
    assert bundle.app_settings.require_auth_by_default is True

    build_res = build_compiled_artifacts(
        bundle.registry,
        output_dir=Path(".shetab"),
        di_graph=bundle.di_graph,
        app_settings=bundle.app_settings,
    )

    manifest = json.loads(build_res.manifest_path.read_text(encoding="utf-8"))
    by_path = {r["path"]: r for r in manifest["routes"]}
    assert by_path["/vault/secret"]["auth"] == {
        "scopes": ["read", "write"],
        "www_authenticate": "Bearer",
    }
    assert by_path["/vault/secret"]["middleware_count"] == 2
    assert by_path["/vault/status"]["is_public"] is True
    assert by_path["/extra/default-auth"]["middleware_count"] == 1

    openapi = json.loads(build_res.openapi_path.read_text(encoding="utf-8"))
    assert "bearerAuth" in openapi["components"]["securitySchemes"]
    assert openapi["paths"]["/extra/default-auth"]["get"]["security"] == [{"bearerAuth": []}]
    assert "security" not in openapi["paths"]["/vault/status"]["get"]

    mod = importlib.import_module(f"{pkg_name}.app_mod")
    in_mem_app = mod.app

    spec = importlib.util.spec_from_file_location(
        "phase2_compiled_app", build_res.compiled_app_path
    )
    assert spec is not None and spec.loader is not None
    compiled_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(compiled_mod)
    aot_app = compiled_mod.app
    assert isinstance(aot_app, Shetab)
    assert aot_app.config.require_auth_by_default is True

    for label, target_app in (("in_memory", in_mem_app), ("aot", aot_app)):
        async with target_app:
            transport = httpx.ASGITransport(app=target_app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                r_pub = await client.get("/vault/status")
                assert r_pub.status_code == 200, label
                assert r_pub.headers["x-mw-trace"] == "ctrl"

                r_unauth = await client.get("/vault/secret")
                assert r_unauth.status_code == 401, label
                assert r_unauth.headers["www-authenticate"] == "Bearer"

                r_forbid = await client.get(
                    "/vault/secret",
                    headers={"Authorization": "Bearer reader"},
                )
                assert r_forbid.status_code == 403, label

                r_ok = await client.get(
                    "/vault/secret",
                    headers={"Authorization": "Bearer writer"},
                )
                assert r_ok.status_code == 200, label
                assert r_ok.json() == {"msg": "hi:vault"}
                assert r_ok.headers["x-mw-trace"] == "route,ctrl"

                r_def_401 = await client.get("/extra/default-auth")
                assert r_def_401.status_code == 401, label
                assert r_def_401.headers["www-authenticate"] == "Bearer"

                r_def_ok = await client.get(
                    "/extra/default-auth",
                    headers={"Authorization": "Bearer reader"},
                )
                assert r_def_ok.status_code == 200, label
                assert r_def_ok.json() == {"protected": True}
                assert r_def_ok.headers["x-mw-trace"] == "router"
