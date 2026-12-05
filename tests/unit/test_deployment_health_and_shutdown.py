"""Unit tests for HealthRegistry, /healthz, /readyz, and ShutdownController."""

from __future__ import annotations

import asyncio
import logging

import httpx
import pytest

from shetabpy import (
    GET,
    HealthRegistry,
    Shetab,
    ShutdownController,
    create_health_router,
)


async def test_health_registry_liveness_and_readiness_checks(
    caplog: pytest.LogCaptureFixture,
) -> None:
    registry = HealthRegistry()
    db_ok = True

    async def check_db() -> bool:
        return db_ok

    def check_broken() -> bool:
        raise RuntimeError("redis down")

    registry.add_check("database", check_db)

    live = await registry.check_liveness()
    assert live.status == "ok"

    ready_ok = await registry.check_readiness()
    assert ready_ok.status == "ok"
    assert ready_ok.checks == {"database": True}

    db_ok = False
    ready_fail = await registry.check_readiness()
    assert ready_fail.status == "unavailable"
    assert ready_fail.checks == {"database": False}

    db_ok = True
    ready_draining = await registry.check_readiness(is_draining=True)
    assert ready_draining.status == "unavailable"
    assert ready_draining.checks["draining"] is False

    registry.add_check("cache", check_broken)
    with caplog.at_level(logging.WARNING, logger="shetabpy.health"):
        ready_exc = await registry.check_readiness()
    assert ready_exc.status == "unavailable"
    assert ready_exc.checks["cache"] is False
    assert any(
        rec.levelname == "WARNING"
        and "cache" in rec.getMessage()
        and "redis down" in str(rec.exc_info)
        for rec in caplog.records
    )


async def test_shutdown_controller_drains_inflight_requests_and_rejects_new_traffic() -> None:
    shutdown = ShutdownController()
    registry = HealthRegistry()
    registry.add_check("app", lambda: True)
    health_router = create_health_router(registry, shutdown)

    entered = asyncio.Event()
    release = asyncio.Event()

    @GET("/slow")
    async def slow() -> dict[str, str]:
        entered.set()
        await release.wait()
        return {"done": "yes"}

    app = Shetab(
        routes=[slow],
        routers=[health_router],
        middlewares=[shutdown.middleware()],
        auto_discover=False,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        inflight_task = asyncio.create_task(client.get("/slow"))
        await entered.wait()
        assert shutdown.active_requests == 1

        drain_task = asyncio.create_task(shutdown.drain(timeout=2.0))
        await asyncio.sleep(0.01)
        assert shutdown.is_draining is True

        # New business requests are rejected with 503 + Retry-After while draining.
        rejected = await client.get("/slow")
        assert rejected.status_code == 503
        assert rejected.headers["retry-after"] == "5"

        # /healthz remains 200 while /readyz transitions to 503.
        live_resp = await client.get("/healthz")
        ready_resp = await client.get("/readyz")
        assert live_resp.status_code == 200
        assert ready_resp.status_code == 503

        # Release the in-flight request; drain completes cleanly.
        release.set()
        inflight_resp = await inflight_task
        drained_cleanly = await drain_task

    assert inflight_resp.status_code == 200
    assert inflight_resp.json() == {"done": "yes"}
    assert drained_cleanly is True
    assert shutdown.active_requests == 0


async def test_shutdown_drain_timeout_returns_false() -> None:
    shutdown = ShutdownController()
    release = asyncio.Event()

    @GET("/hang")
    async def hang() -> dict[str, bool]:
        await release.wait()
        return {"ok": True}

    app = Shetab(routes=[hang], middlewares=[shutdown.middleware()], auto_discover=False)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        task = asyncio.create_task(client.get("/hang"))
        await asyncio.sleep(0.01)
        timed_out = await shutdown.drain(timeout=0.02)
        assert timed_out is False
        release.set()
        await task
