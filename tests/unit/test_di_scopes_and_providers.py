"""Unit tests for PEP 695 Inject[T], @Service, @Provider, scopes, teardown, and overrides."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from typing import Annotated, Protocol

import pytest

from shetabpy import (
    DependencyGraph,
    DIContainer,
    Inject,
    Provider,
    Scope,
    Service,
)
from shetabpy.di import extract_inject_type, get_provider_metadata, get_service_metadata


class ClockProtocol(Protocol):
    def now(self) -> int: ...


@Service
class DefaultSingleton:
    pass


@Service(scope=Scope.APPLICATION, provides=ClockProtocol)
class FixedClock:
    def now(self) -> int:
        return 12345


@Service(scope=Scope.REQUEST)
class RequestTracker:
    def __init__(self, clock: Inject[ClockProtocol]) -> None:
        self.clock = clock


@Service(scope=Scope.TRANSIENT)
class TransientToken:
    _counter = 0

    def __init__(self) -> None:
        type(self)._counter += 1
        self.seq = type(self)._counter


_teardown_log: list[str] = []


@Provider(scope=Scope.REQUEST)
async def async_resource_provider() -> AsyncIterator[str]:
    _teardown_log.append("async:open")
    try:
        yield "async-handle"
    except BaseException as exc:
        _teardown_log.append(f"async:error:{type(exc).__name__}")
        raise
    finally:
        _teardown_log.append("async:close")


@Provider(scope=Scope.TRANSIENT)
def sync_resource_provider() -> Iterator[bytes]:
    _teardown_log.append("sync:open")
    try:
        yield b"sync-handle"
    finally:
        _teardown_log.append("sync:close")


@Provider(scope=Scope.APPLICATION)
async def app_resource_provider() -> AsyncIterator[dict[str, str]]:
    _teardown_log.append("app:open")
    try:
        yield {"pool": "ready"}
    finally:
        _teardown_log.append("app:close")


def test_pep695_inject_extraction_and_metadata_only_decorators() -> None:
    def sample(
        a: Inject[FixedClock],
        b: Annotated[Inject[RequestTracker], "meta"],
        c: str,
    ) -> None:
        del a, b, c

    from typing import get_type_hints

    hints = get_type_hints(sample, include_extras=True)
    assert extract_inject_type(hints["a"]) == (True, FixedClock)
    assert extract_inject_type(hints["b"]) == (True, RequestTracker)
    assert extract_inject_type(hints["c"]) == (False, str)

    assert get_service_metadata(DefaultSingleton) is not None
    assert get_service_metadata(DefaultSingleton) == get_service_metadata(DefaultSingleton)
    svc_meta = get_service_metadata(FixedClock)
    assert svc_meta is not None
    assert svc_meta.scope == Scope.APPLICATION
    assert svc_meta.provides is ClockProtocol

    prov_meta = get_provider_metadata(async_resource_provider)
    assert prov_meta is not None
    assert prov_meta.scope == Scope.REQUEST


async def test_container_scopes_singleton_request_and_transient() -> None:
    graph = DependencyGraph()
    graph.add_service(DefaultSingleton)
    graph.add_service(FixedClock)
    graph.add_service(RequestTracker)
    graph.add_service(TransientToken)
    graph.validate()

    container = DIContainer(graph)
    await container.startup()
    try:
        s1 = await container.resolve(DefaultSingleton)
        s2 = await container.resolve(DefaultSingleton)
        assert s1 is s2

        async with container.create_request_scope() as req1:
            r1a = await req1.resolve(RequestTracker)
            r1b = await req1.resolve(RequestTracker)
            assert r1a is r1b
            assert r1a.clock.now() == 12345

            t1 = await req1.resolve(TransientToken)
            t2 = await req1.resolve(TransientToken)
            assert t1 is not t2
            assert t1.seq != t2.seq

        async with container.create_request_scope() as req2:
            r2 = await req2.resolve(RequestTracker)
            assert r2 is not r1a
            assert r2.clock is r1a.clock
    finally:
        await container.shutdown()


async def test_generator_providers_teardown_on_success_and_exception() -> None:
    _teardown_log.clear()
    graph = DependencyGraph()
    graph.add_provider(async_resource_provider)
    graph.add_provider(sync_resource_provider)
    graph.add_provider(app_resource_provider)
    graph.validate()

    container = DIContainer(graph)
    await container.startup()
    assert _teardown_log == ["app:open"]

    async with container.create_request_scope() as req:
        val_a = await req.resolve(str)
        val_b = await req.resolve(bytes)
        assert val_a == "async-handle"
        assert val_b == b"sync-handle"
    assert _teardown_log == [
        "app:open",
        "async:open",
        "sync:open",
        "sync:close",
        "async:close",
    ]

    _teardown_log.clear()
    with pytest.raises(RuntimeError, match="handler crash"):
        async with container.create_request_scope() as req_err:
            await req_err.resolve(str)
            raise RuntimeError("handler crash")
    assert _teardown_log == ["async:open", "async:error:RuntimeError", "async:close"]

    _teardown_log.clear()
    await container.shutdown()
    assert _teardown_log == ["app:close"]


async def test_overrides_support_class_instance_and_context_manager() -> None:
    class FakeClock:
        def now(self) -> int:
            return 999

    graph = DependencyGraph()
    graph.add_service(FixedClock)
    graph.validate()
    container = DIContainer(graph)
    await container.startup()

    try:
        with container.override(ClockProtocol, FakeClock):
            fake = await container.resolve(ClockProtocol)
            assert isinstance(fake, FakeClock)
            assert fake.now() == 999

        restored = await container.resolve(ClockProtocol)
        assert isinstance(restored, FixedClock)
        assert restored.now() == 12345

        fake_instance = FakeClock()
        container.override(ClockProtocol, fake_instance)
        assert await container.resolve(ClockProtocol) is fake_instance
        container.clear_overrides()
        assert await container.resolve(ClockProtocol) is restored
    finally:
        await container.shutdown()


async def test_di_container_startup_cancellation_rolls_back_initialized_singletons() -> None:
    events: list[str] = []

    @Provider(scope=Scope.APPLICATION)
    async def opened_resource() -> AsyncIterator[str]:
        events.append("open")
        try:
            yield "ready"
        finally:
            events.append("closed")

    @Provider(scope=Scope.APPLICATION)
    async def blocking_resource(dep: Inject[str]) -> int:
        del dep
        await asyncio.sleep(10)
        return 1

    graph = DependencyGraph()
    graph.add_provider(opened_resource)
    graph.add_provider(blocking_resource)
    graph.validate()
    container = DIContainer(graph)

    task = asyncio.create_task(container.startup())
    await asyncio.sleep(0.01)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert events == ["open", "closed"]
