"""Phase 7 production-ready application example.

Features:
- Environment-driven ShetabConfig + JSON structured logging
- Security headers + graceful request-draining middleware
- /healthz liveness and /readyz readiness probes
- DI service injection
- Compatible with both Persistent Worker (`shetabpy start`) and Ephemeral (`EphemeralAdapter`)

Build & run:
    uv run shetabpy build --scan examples.production_app
    uv run shetabpy start --workers 2
"""

from __future__ import annotations

from shetabpy import (
    GET,
    HealthRegistry,
    Inject,
    Scope,
    SecurityHeadersConfig,
    Service,
    Shetab,
    ShetabConfig,
    ShutdownController,
    create_health_router,
)


@Service(scope=Scope.APPLICATION)
class RuntimeInfoService:
    def __init__(self, config: Inject[ShetabConfig]) -> None:
        self.app_name = config.app_name
        self.environment = config.environment


@GET("/")
async def index(info: Inject[RuntimeInfoService]) -> dict[str, str]:
    return {"app": info.app_name, "environment": info.environment}


health_registry = HealthRegistry()
health_registry.add_check("config", lambda: True)
shutdown_controller = ShutdownController()
health_router = create_health_router(health_registry, shutdown_controller)

app = Shetab(
    config=ShetabConfig(app_name="ShetabProdExample"),
    routers=[health_router],
    routes=[index],
    services=[RuntimeInfoService],
    security_headers=SecurityHeadersConfig(),
    middlewares=[shutdown_controller.middleware()],
    auto_discover=False,
)


@app.on_shutdown
async def drain_requests() -> None:
    await shutdown_controller.drain(timeout=10.0)
