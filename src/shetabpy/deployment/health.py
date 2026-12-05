"""Liveness (/healthz) and readiness (/readyz) checks and router builder."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from shetabpy.deployment.shutdown import ShutdownController
from shetabpy.http.response import JSONResponse
from shetabpy.routing.router import Router

HealthCheckFn = Callable[[], Awaitable[bool] | bool]


@dataclass(frozen=True, slots=True)
class HealthCheckResult:
    """Aggregated health or readiness probe result."""

    status: Literal["ok", "unavailable"]
    checks: dict[str, bool]


class HealthRegistry:
    """Instance-scoped registry of readiness health checks."""

    def __init__(self, *, logger: logging.Logger | None = None) -> None:
        self._checks: dict[str, HealthCheckFn] = {}
        self._logger: logging.Logger = (
            logger if logger is not None else logging.getLogger("shetabpy.health")
        )

    def add_check(self, name: str, check: HealthCheckFn) -> None:
        """Register a named sync or async readiness check."""
        self._checks[name] = check

    async def check_liveness(self) -> HealthCheckResult:
        """Return process liveness status."""
        return HealthCheckResult(status="ok", checks={})

    async def check_readiness(self, *, is_draining: bool = False) -> HealthCheckResult:
        """Evaluate all readiness checks and draining state."""
        results: dict[str, bool] = {}
        all_ok = not is_draining

        for name, check_fn in self._checks.items():
            try:
                outcome = check_fn()
                passed = bool(await outcome) if inspect.isawaitable(outcome) else bool(outcome)
            except Exception as exc:
                self._logger.warning(
                    "Readiness check %r raised an exception",
                    name,
                    extra={"check": name},
                    exc_info=exc,
                )
                passed = False
            results[name] = passed
            if not passed:
                all_ok = False

        if is_draining:
            results["draining"] = False

        return HealthCheckResult(
            status="ok" if all_ok else "unavailable",
            checks=results,
        )


def create_health_router(
    registry: HealthRegistry,
    shutdown: ShutdownController | None = None,
    *,
    health_path: str = "/healthz",
    ready_path: str = "/readyz",
) -> Router:
    """Create a Router exposing /healthz liveness and /readyz readiness endpoints."""
    router = Router()

    @router.get(health_path, tags=("ops",), summary="Liveness probe")
    async def healthz() -> JSONResponse:
        res = await registry.check_liveness()
        return JSONResponse({"status": res.status}, status_code=200)

    @router.get(ready_path, tags=("ops",), summary="Readiness probe")
    async def readyz() -> JSONResponse:
        draining = shutdown.is_draining if shutdown is not None else False
        res = await registry.check_readiness(is_draining=draining)
        status_code = 200 if res.status == "ok" else 503
        return JSONResponse(
            {"status": res.status, "checks": res.checks},
            status_code=status_code,
        )

    return router
