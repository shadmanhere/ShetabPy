"""Unit tests for LifecycleManager and ASGI lifespan handling."""

from __future__ import annotations

import asyncio

import pytest

from shetabpy.core.asgi import ASGIEvent, LifespanScope
from shetabpy.core.lifecycle import LifecycleManager
from shetabpy.exceptions import LifecycleError


async def test_startup_fifo_and_shutdown_lifo() -> None:
    manager = LifecycleManager()
    events: list[str] = []

    def sync_start() -> None:
        events.append("start:1")

    async def async_start() -> None:
        events.append("start:2")

    def sync_stop() -> None:
        events.append("stop:1")

    async def async_stop() -> None:
        events.append("stop:2")

    manager.on_startup(sync_start)
    manager.on_startup(async_start)
    manager.on_shutdown(sync_stop)
    manager.on_shutdown(async_stop)

    assert manager.state == "created"
    await manager.startup()
    assert manager.state == "running"
    await manager.startup()  # idempotent when running
    await manager.shutdown()
    assert manager.state == "stopped"
    assert events == ["start:1", "start:2", "stop:2", "stop:1"]


async def test_startup_failure_rolls_back_with_shutdown_hooks() -> None:
    manager = LifecycleManager()
    events: list[str] = []

    def good_start() -> None:
        events.append("start:ok")

    def failing_start() -> None:
        raise RuntimeError("boom")

    def cleanup() -> None:
        events.append("cleanup")

    manager.on_startup(good_start)
    manager.on_startup(failing_start)
    manager.on_shutdown(cleanup)

    with pytest.raises(LifecycleError, match="boom"):
        await manager.startup()

    assert manager.state == "failed"
    assert events == ["start:ok", "cleanup"]


async def test_shutdown_runs_all_hooks_even_if_one_fails() -> None:
    manager = LifecycleManager()
    ran: list[str] = []

    manager.on_shutdown(lambda: ran.append("first"))
    manager.on_shutdown(lambda: (_ for _ in ()).throw(RuntimeError("stop-fail")))
    manager.on_shutdown(lambda: ran.append("third"))

    await manager.startup()
    with pytest.raises(LifecycleError, match="stop-fail"):
        await manager.shutdown()

    assert manager.state == "failed"
    assert ran == ["third", "first"]


async def test_asgi_lifespan_protocol_success() -> None:
    manager = LifecycleManager()
    order: list[str] = []
    manager.on_startup(lambda: order.append("up"))
    manager.on_shutdown(lambda: order.append("down"))

    incoming: list[ASGIEvent] = [
        {"type": "lifespan.startup"},
        {"type": "lifespan.shutdown"},
    ]
    sent: list[dict[str, object]] = []

    async def receive() -> ASGIEvent:
        return incoming.pop(0)

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    scope: LifespanScope = {"type": "lifespan"}
    await manager.handle_lifespan(scope, receive, send)

    assert order == ["up", "down"]
    assert sent == [
        {"type": "lifespan.startup.complete"},
        {"type": "lifespan.shutdown.complete"},
    ]


async def test_asgi_lifespan_protocol_startup_failure() -> None:
    manager = LifecycleManager()

    def broken() -> None:
        raise RuntimeError("db unreachable")

    manager.on_startup(broken)

    incoming: list[ASGIEvent] = [{"type": "lifespan.startup"}]
    sent: list[dict[str, object]] = []

    async def receive() -> ASGIEvent:
        return incoming.pop(0)

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    await manager.handle_lifespan({"type": "lifespan"}, receive, send)

    assert len(sent) == 1
    assert sent[0]["type"] == "lifespan.startup.failed"
    assert "db unreachable" in str(sent[0]["message"])


async def test_startup_cancellation_runs_rollback_and_propagates_cancelled_error() -> None:
    manager = LifecycleManager()
    events: list[str] = []

    async def slow_start() -> None:
        events.append("start")
        await asyncio.sleep(10)

    def cleanup() -> None:
        events.append("cleanup")

    manager.on_startup(slow_start)
    manager.on_shutdown(cleanup)

    task = asyncio.create_task(manager.startup())
    await asyncio.sleep(0.01)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert manager.state == "failed"
    assert events == ["start", "cleanup"]


async def test_shutdown_preserves_multiple_errors_and_exception_group_cause() -> None:
    manager = LifecycleManager()

    def fail_one() -> None:
        raise ValueError("first-err")

    def fail_two() -> None:
        raise RuntimeError("second-err")

    manager.on_shutdown(fail_one)
    manager.on_shutdown(fail_two)

    await manager.startup()
    with pytest.raises(LifecycleError) as exc_info:
        await manager.shutdown()

    err = exc_info.value
    assert len(err.errors) == 2
    assert isinstance(err.__cause__, ExceptionGroup)
