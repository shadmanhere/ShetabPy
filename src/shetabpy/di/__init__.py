"""Type-driven dependency injection primitives for ShetabPy."""

from shetabpy.di.container import UNSET, DIContainer, OverrideHandle, RequestScope
from shetabpy.di.providers import (
    DependencyParam,
    Provider,
    ProviderDecorator,
    ProviderKind,
    ProviderMetadata,
    ProviderSpec,
    Service,
    ServiceDecorator,
    ServiceMetadata,
    get_provider_metadata,
    get_service_metadata,
    inspect_provider,
    inspect_service,
)
from shetabpy.di.resolver import DependencyGraph
from shetabpy.di.scopes import Inject, Scope, extract_inject_type

__all__ = [
    "UNSET",
    "DIContainer",
    "DependencyGraph",
    "DependencyParam",
    "Inject",
    "OverrideHandle",
    "Provider",
    "ProviderDecorator",
    "ProviderKind",
    "ProviderMetadata",
    "ProviderSpec",
    "RequestScope",
    "Scope",
    "Service",
    "ServiceDecorator",
    "ServiceMetadata",
    "extract_inject_type",
    "get_provider_metadata",
    "get_service_metadata",
    "inspect_provider",
    "inspect_service",
]
