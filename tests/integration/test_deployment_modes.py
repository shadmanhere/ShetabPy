"""Integration tests verifying Persistent Worker and Ephemeral execution modes."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import httpx
import pytest

from shetabpy import (
    ConfigurationError,
    EphemeralAdapter,
    PersistentWorkerAdapter,
    RuntimeProfile,
    Shetab,
    ShetabConfig,
)
from shetabpy.core.compiler import build_application_components, build_compiled_artifacts


async def test_same_compiled_app_runs_in_persistent_and_ephemeral_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_name = "dual_mode_pkg"
    pkg_dir = tmp_path / pkg_name
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "app_mod.py").write_text(
        """from __future__ import annotations

from pydantic import BaseModel

from shetabpy import (
    GET,
    POST,
    HealthRegistry,
    Inject,
    Scope,
    Service,
    ShetabConfig,
    create_health_router,
)


class EchoIn(BaseModel):
    message: str


@Service(scope=Scope.APPLICATION)
class AppMeta:
    def __init__(self, config: Inject[ShetabConfig]) -> None:
        self.app_name = config.app_name


@GET("/hello")
async def hello(meta: Inject[AppMeta]) -> dict[str, str]:
    return {"app": meta.app_name}


@POST("/echo", status_code=201)
async def echo(data: EchoIn) -> dict[str, str]:
    return {"echo": data.message}


health_registry = HealthRegistry()
health_router = create_health_router(health_registry)
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    for name in list(sys.modules):
        if name == pkg_name or name.startswith(f"{pkg_name}."):
            del sys.modules[name]

    cfg = ShetabConfig(app_name="DualModeApp")
    registry, di_graph = build_application_components(scan=[pkg_name], config=cfg)
    build_res = build_compiled_artifacts(registry, output_dir=Path(".shetab"), di_graph=di_graph)

    spec = importlib.util.spec_from_file_location("dual_mode_compiled", build_res.compiled_app_path)
    assert spec is not None
    assert spec.loader is not None
    compiled_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(compiled_mod)

    # 1. Persistent Worker mode (long-lived ASGI app across multiple requests).
    persistent_app = compiled_mod.create_compiled_app(cfg)
    assert isinstance(persistent_app, Shetab)
    async with persistent_app:
        transport = httpx.ASGITransport(app=persistent_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            p_hello = await client.get("/hello")
            p_echo = await client.post("/echo", json={"message": "world"})
            p_health = await client.get("/healthz")
            p_ready = await client.get("/readyz")

    assert p_hello.status_code == 200
    assert p_hello.json() == {"app": "DualModeApp"}
    assert p_echo.status_code == 201
    assert p_echo.json() == {"echo": "world"}
    assert p_health.status_code == 200
    assert p_ready.status_code == 200

    # 2. Ephemeral / Serverless mode (cold-start per-invocation startup + shutdown).
    ephemeral = EphemeralAdapter(lambda: compiled_mod.create_compiled_app(cfg))
    ev_hello = await ephemeral.handle_http_event(
        {
            "version": "2.0",
            "rawPath": "/hello",
            "rawQueryString": "",
            "headers": {},
            "requestContext": {"http": {"method": "GET"}},
        }
    )
    ev_echo = await ephemeral.handle_http_event(
        {
            "version": "2.0",
            "rawPath": "/echo",
            "rawQueryString": "",
            "headers": {"content-type": "application/json"},
            "requestContext": {"http": {"method": "POST"}},
            "body": json.dumps({"message": "world"}),
            "isBase64Encoded": False,
        }
    )

    assert ev_hello["statusCode"] == 200
    assert json.loads(str(ev_hello["body"])) == {"app": "DualModeApp"}
    assert ev_echo["statusCode"] == 201
    assert json.loads(str(ev_echo["body"])) == {"echo": "world"}


def test_persistent_worker_adapter_validates_uvicorn_options() -> None:
    cfg = ShetabConfig(log_level="WARNING")
    app = Shetab(auto_discover=False)

    with pytest.raises(ConfigurationError, match="import string"):
        PersistentWorkerAdapter.build_uvicorn_kwargs(
            app,
            RuntimeProfile(workers=2),
            cfg,
        )

    kwargs = PersistentWorkerAdapter.build_uvicorn_kwargs(
        "shetabpy.deployment.adapters:load_compiled_app_from_env",
        RuntimeProfile(host="0.0.0.0", port=9000, workers=4),
        cfg,
        factory=True,
    )
    assert kwargs["host"] == "0.0.0.0"
    assert kwargs["port"] == 9000
    assert kwargs["workers"] == 4
    assert kwargs["log_level"] == "warning"
    assert kwargs["factory"] is True
