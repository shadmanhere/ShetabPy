"""Metadata-only @Service and @Provider decorators and provider inspection."""

from __future__ import annotations

import inspect
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Callable,
    Generator,
    Iterable,
    Iterator,
)
from dataclasses import dataclass
from typing import Literal, Protocol, get_args, get_origin, get_type_hints, overload

from shetabpy.core.metadata import get_transactional_metadata, is_async_session_token
from shetabpy.di.scopes import Scope, extract_inject_type
from shetabpy.exceptions import DIError

SERVICE_META_ATTR = "__shetab_service_meta__"
PROVIDER_META_ATTR = "__shetab_provider_meta__"

ProviderKind = Literal[
    "class",
    "sync_factory",
    "async_factory",
    "sync_generator",
    "async_generator",
    "instance",
]


@dataclass(frozen=True, slots=True)
class ServiceMetadata:
    """Immutable metadata attached by @Service onto a class."""

    scope: Scope = Scope.APPLICATION
    provides: object | None = None


@dataclass(frozen=True, slots=True)
class ProviderMetadata:
    """Immutable metadata attached by @Provider onto a factory function."""

    scope: Scope = Scope.TRANSIENT
    provides: object | None = None


class ServiceDecorator(Protocol):
    """Protocol preserving decorated service class types."""

    def __call__[TCls: type[object]](self, target_cls: TCls, /) -> TCls: ...


class ProviderDecorator(Protocol):
    """Protocol preserving decorated provider factory types."""

    def __call__[TFunc: Callable[..., object]](self, target_fn: TFunc, /) -> TFunc: ...


@overload
def Service[TCls: type[object]](cls: TCls, /) -> TCls: ...


@overload
def Service(
    cls: None = None,
    /,
    *,
    scope: Scope = Scope.APPLICATION,
    provides: object | None = None,
) -> ServiceDecorator: ...


def Service(
    cls: type[object] | None = None,
    /,
    *,
    scope: Scope = Scope.APPLICATION,
    provides: object | None = None,
) -> type[object] | ServiceDecorator:
    """Declare a class as an injectable DI service without mutating global state."""
    meta = ServiceMetadata(scope=scope, provides=provides)

    def decorator[TCls: type[object]](target_cls: TCls) -> TCls:
        setattr(target_cls, SERVICE_META_ATTR, meta)
        return target_cls

    if cls is not None:
        return decorator(cls)
    return decorator


@overload
def Provider[TFunc: Callable[..., object]](func: TFunc, /) -> TFunc: ...


@overload
def Provider(
    func: None = None,
    /,
    *,
    scope: Scope = Scope.TRANSIENT,
    provides: object | None = None,
) -> ProviderDecorator: ...


def Provider(
    func: Callable[..., object] | None = None,
    /,
    *,
    scope: Scope = Scope.TRANSIENT,
    provides: object | None = None,
) -> Callable[..., object] | ProviderDecorator:
    """Declare a sync/async function or generator as a DI provider."""
    meta = ProviderMetadata(scope=scope, provides=provides)

    def decorator[TFunc: Callable[..., object]](target_fn: TFunc) -> TFunc:
        setattr(target_fn, PROVIDER_META_ATTR, meta)
        return target_fn

    if func is not None:
        return decorator(func)
    return decorator


def get_service_metadata(obj: object) -> ServiceMetadata | None:
    """Return attached ServiceMetadata from *obj*, or None."""
    raw = getattr(obj, SERVICE_META_ATTR, None)
    return raw if isinstance(raw, ServiceMetadata) else None


def get_provider_metadata(obj: object) -> ProviderMetadata | None:
    """Return attached ProviderMetadata from *obj*, or None."""
    raw = getattr(obj, PROVIDER_META_ATTR, None)
    return raw if isinstance(raw, ProviderMetadata) else None


@dataclass(frozen=True, slots=True)
class DependencyParam:
    """A single Inject[T] dependency parameter required by a provider or route."""

    name: str
    token: object
    has_default: bool = False
    default: object = None


@dataclass(frozen=True, slots=True)
class ProviderSpec:
    """Validated compile-time specification for a registered DI provider."""

    token: object
    scope: Scope
    kind: ProviderKind
    target: object
    target_module: str
    target_qualname: str
    dependencies: tuple[DependencyParam, ...]
    concrete_type: type[object] | None = None


def token_label(token: object) -> str:
    """Return a readable identifier for a DI token."""
    qualname = getattr(token, "__qualname__", None)
    if isinstance(qualname, str):
        return qualname
    name = getattr(token, "__name__", None)
    if isinstance(name, str):
        return name
    return repr(token)


def extract_callable_dependencies(
    target: Callable[..., object],
    *,
    skip_self: bool = False,
    owner_label: str | None = None,
) -> tuple[DependencyParam, ...]:
    """Inspect *target* signature and extract all Inject[T] parameters."""
    label = owner_label or target.__qualname__
    sig = inspect.signature(target)
    try:
        hints = get_type_hints(target, include_extras=True)
    except Exception as exc:
        raise DIError(f"Failed to resolve type hints for {label!r}: {exc}") from exc

    params = list(sig.parameters.values())
    if skip_self:
        if not params:
            return ()
        params = params[1:]

    deps: list[DependencyParam] = []
    for param in params:
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            if param.default is inspect.Parameter.empty:
                continue
            continue
        has_default = param.default is not inspect.Parameter.empty
        default_val = param.default if has_default else None

        if param.name not in hints:
            if has_default:
                continue
            raise DIError(
                f"Required parameter {param.name!r} on {label!r} is missing an "
                "Inject[T] annotation."
            )

        is_inject, token = extract_inject_type(hints[param.name])
        if is_inject:
            deps.append(
                DependencyParam(
                    name=param.name,
                    token=token,
                    has_default=has_default,
                    default=default_val,
                )
            )
        elif not has_default:
            raise DIError(
                f"Required parameter {param.name!r} on {label!r} must be annotated with "
                "Inject[T] or provide a default value."
            )

    return tuple(deps)


def _unwrap_generator_yield_type(return_annotation: object, *, is_async: bool) -> object:
    origin = get_origin(return_annotation)
    expected_origins = (
        (AsyncIterator, AsyncGenerator, AsyncIterable)
        if is_async
        else (Iterator, Generator, Iterable)
    )
    if origin in expected_origins:
        args = get_args(return_annotation)
        if args:
            return args[0]
    return return_annotation


def inspect_service(cls: type[object], metadata: ServiceMetadata | None = None) -> ProviderSpec:
    """Build a ProviderSpec from a @Service class."""
    meta = metadata or get_service_metadata(cls) or ServiceMetadata()
    token: object = meta.provides if meta.provides is not None else cls

    deps: tuple[DependencyParam, ...] = ()
    if cls.__init__ is not object.__init__:
        deps = extract_callable_dependencies(
            cls.__init__,
            skip_self=True,
            owner_label=f"{cls.__qualname__}.__init__",
        )

    tx_methods = [
        (attr_name, raw_attr)
        for attr_name, raw_attr in cls.__dict__.items()
        if callable(raw_attr) and get_transactional_metadata(raw_attr) is not None
    ]
    if tx_methods:
        for attr_name, raw_attr in tx_methods:
            if not inspect.iscoroutinefunction(raw_attr):
                raise DIError(
                    f"@Transactional on service method {cls.__qualname__}.{attr_name} "
                    "requires an async def method."
                )
        if not any(is_async_session_token(dep.token) for dep in deps):
            raise DIError(
                f"@Transactional service {cls.__qualname__!r} requires an "
                "Inject[AsyncSession] constructor dependency."
            )

    return ProviderSpec(
        token=token,
        scope=meta.scope,
        kind="class",
        target=cls,
        target_module=cls.__module__,
        target_qualname=cls.__qualname__,
        dependencies=deps,
        concrete_type=cls,
    )


def inspect_provider(
    func: Callable[..., object],
    metadata: ProviderMetadata | None = None,
) -> ProviderSpec:
    """Build a ProviderSpec from a @Provider factory or generator function."""
    meta = metadata or get_provider_metadata(func) or ProviderMetadata()
    try:
        hints = get_type_hints(func, include_extras=True)
    except Exception as exc:
        raise DIError(
            f"Failed to resolve type hints for provider {func.__qualname__!r}: {exc}"
        ) from exc

    kind: ProviderKind
    if inspect.isasyncgenfunction(func):
        kind = "async_generator"
    elif inspect.isgeneratorfunction(func):
        kind = "sync_generator"
    elif inspect.iscoroutinefunction(func):
        kind = "async_factory"
    else:
        kind = "sync_factory"

    token: object | None = meta.provides
    if token is None:
        raw_ret = hints.get("return", inspect.Signature.empty)
        if raw_ret is inspect.Signature.empty or raw_ret is type(None):
            raise DIError(
                f"Provider {func.__qualname__!r} must declare a return type annotation or "
                "`provides=...` token."
            )
        if kind == "async_generator":
            token = _unwrap_generator_yield_type(raw_ret, is_async=True)
        elif kind == "sync_generator":
            token = _unwrap_generator_yield_type(raw_ret, is_async=False)
        else:
            token = raw_ret

        if token is inspect.Signature.empty or token is type(None):
            raise DIError(
                f"Generator provider {func.__qualname__!r} must yield a typed dependency or "
                "specify `provides=...`."
            )

    deps = extract_callable_dependencies(func, skip_self=False, owner_label=func.__qualname__)
    return ProviderSpec(
        token=token,
        scope=meta.scope,
        kind=kind,
        target=func,
        target_module=func.__module__,
        target_qualname=func.__qualname__,
        dependencies=deps,
    )
