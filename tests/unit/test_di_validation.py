"""Unit tests for build-time DI graph validation (missing, cycles, captive scopes)."""

from __future__ import annotations

import pytest

from shetabpy import (
    CaptiveDependencyError,
    CircularDependencyError,
    DependencyGraph,
    DIError,
    DuplicateProviderError,
    Inject,
    MissingProviderError,
    Provider,
    Scope,
    Service,
)


class UnregisteredDep:
    pass


@Service
class NeedsMissing:
    def __init__(self, missing: Inject[UnregisteredDep]) -> None:
        self.missing = missing


@Service
class DuplicateOne:
    pass


@Service(provides=DuplicateOne)
class DuplicateTwo:
    pass


@Service
class CycleA:
    def __init__(self, b: Inject[CycleB]) -> None:
        self.b = b


@Service
class CycleB:
    def __init__(self, a: Inject[CycleA]) -> None:
        self.a = a


@Service(scope=Scope.REQUEST)
class RequestSession:
    pass


@Service(scope=Scope.APPLICATION)
class DirectCaptiveSingleton:
    def __init__(self, session: Inject[RequestSession]) -> None:
        self.session = session


@Service(scope=Scope.TRANSIENT)
class TransientBridge:
    def __init__(self, session: Inject[RequestSession]) -> None:
        self.session = session


@Service(scope=Scope.APPLICATION)
class TransitiveCaptiveSingleton:
    def __init__(self, bridge: Inject[TransientBridge]) -> None:
        self.bridge = bridge


@Service
class UnannotatedRequiredParam:
    def __init__(self, value: str) -> None:
        self.value = value


@Provider
def untyped_provider():  # type: ignore[no-untyped-def]
    return "x"


def test_missing_provider_raises_clear_error() -> None:
    graph = DependencyGraph()
    graph.add_service(NeedsMissing)
    with pytest.raises(MissingProviderError, match="UnregisteredDep"):
        graph.validate()

    empty = DependencyGraph()
    with pytest.raises(MissingProviderError, match="UnregisteredDep"):
        empty.validate(required_tokens=[UnregisteredDep])


def test_duplicate_provider_rejected() -> None:
    graph = DependencyGraph()
    graph.add_service(DuplicateOne)
    with pytest.raises(DuplicateProviderError, match="DuplicateOne"):
        graph.add_service(DuplicateTwo)


def test_circular_dependency_detected() -> None:
    graph = DependencyGraph()
    graph.add_service(CycleA)
    graph.add_service(CycleB)
    with pytest.raises(CircularDependencyError, match="CycleA -> CycleB -> CycleA"):
        graph.validate()


def test_direct_and_transitive_captive_dependencies_detected() -> None:
    direct = DependencyGraph()
    direct.add_service(RequestSession)
    direct.add_service(DirectCaptiveSingleton)
    with pytest.raises(CaptiveDependencyError, match="DirectCaptiveSingleton"):
        direct.validate()

    transitive = DependencyGraph()
    transitive.add_service(RequestSession)
    transitive.add_service(TransientBridge)
    transitive.add_service(TransitiveCaptiveSingleton)
    with pytest.raises(
        CaptiveDependencyError,
        match="TransitiveCaptiveSingleton -> TransientBridge -> RequestSession",
    ):
        transitive.validate()


def test_invalid_service_and_provider_signatures_rejected() -> None:
    graph = DependencyGraph()
    with pytest.raises(DIError, match="Inject\\[T\\]"):
        graph.add_service(UnannotatedRequiredParam)

    with pytest.raises(DIError, match="return type annotation"):
        graph.add_provider(untyped_provider)  # type: ignore[arg-type]
