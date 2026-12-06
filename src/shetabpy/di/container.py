"""Runtime DI container with RequestScope, ApplicationScope, teardown, and test overrides."""

from __future__ import annotations

import inspect
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Generator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, suppress
from types import TracebackType
from typing import TYPE_CHECKING, Final, cast

from shetabpy.core.metadata import get_transactional_metadata, is_async_session_token
from shetabpy.di.providers import ProviderSpec, inspect_service, token_label

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
from shetabpy.di.resolver import DependencyGraph
from shetabpy.di.scopes import Scope
from shetabpy.exceptions import DIError, MissingProviderError

UNSET: Final[object] = object()


class RequestScope:
    """Per-request dependency cache and deterministic AsyncExitStack teardown."""

    def __init__(self, container: DIContainer) -> None:
        self._container = container
        self._cache: dict[object, object] = {}
        self._exit_stack: AsyncExitStack = AsyncExitStack()

    async def __aenter__(self) -> RequestScope:
        await self._exit_stack.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        try:
            await self._exit_stack.__aexit__(exc_type, exc, tb)
        finally:
            self._cache.clear()

    async def resolve[T](self, token: type[T]) -> T:
        """Resolve *token* within this request scope."""
        return cast("T", await self._container.resolve(token, request_scope=self))

    async def resolve_token(self, token: object) -> object:
        """Resolve an arbitrary DI token within this request scope."""
        return await self._container.resolve(token, request_scope=self)

    def get_cached(self, token: object) -> tuple[bool, object]:
        """Return (found, value) from the per-request cache."""
        if token in self._cache:
            return (True, self._cache[token])
        return (False, None)

    def set_cached(self, token: object, value: object) -> None:
        """Store a resolved request-scoped dependency instance."""
        self._cache[token] = value

    @property
    def exit_stack(self) -> AsyncExitStack:
        """Return the AsyncExitStack managing request-end resource cleanup."""
        return self._exit_stack


class OverrideHandle:
    """Context manager for temporarily or persistently overriding a DI token."""

    def __init__(
        self,
        container: DIContainer,
        token: object,
        had_previous: bool,
        previous_value: object,
    ) -> None:
        self._container = container
        self._token = token
        self._had_previous = had_previous
        self._previous_value = previous_value

    def restore(self) -> None:
        """Restore the previous override state for this token."""
        if self._had_previous:
            self._container.set_override_raw(self._token, self._previous_value)
        else:
            self._container.remove_override(self._token)

    def __enter__(self) -> OverrideHandle:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        del exc_type, exc, tb
        self.restore()


class DIContainer:
    """Instance-scoped DI container managing APPLICATION, REQUEST, and TRANSIENT scopes."""

    def __init__(self, graph: DependencyGraph | None = None) -> None:
        self.graph: DependencyGraph = graph if graph is not None else DependencyGraph()
        self._app_singletons: dict[object, object] = {}
        self._app_exit_stack: AsyncExitStack | None = None
        self._overrides: dict[object, object] = {}

    def create_request_scope(self) -> RequestScope:
        """Create a new RequestScope bound to this container."""
        return RequestScope(self)

    @property
    def has_overrides(self) -> bool:
        """Return True if any DI test overrides are currently active."""
        return bool(self._overrides)

    def get_singleton(self, token: object) -> object:
        """Fast O(1) lookup for a cached APPLICATION singleton, or UNSET if uninitialized."""
        return self._app_singletons.get(token, UNSET)

    def set_override_raw(self, token: object, replacement: object) -> None:
        """Directly assign an override entry for *token*."""
        self._overrides[token] = replacement

    def remove_override(self, token: object) -> None:
        """Remove an override entry for *token* if present."""
        self._overrides.pop(token, None)

    def override(self, token: object, replacement: object) -> OverrideHandle:
        """Override *token* for testing (supports both persistent and `with` usage)."""
        had_previous = token in self._overrides
        previous = self._overrides.get(token)
        self._overrides[token] = replacement
        return OverrideHandle(self, token, had_previous, previous)

    def clear_overrides(self) -> None:
        """Clear all registered test overrides."""
        self._overrides.clear()

    async def startup(self) -> None:
        """Validate graph if needed and initialize APPLICATION-scoped providers."""
        if not self.graph.is_validated:
            self.graph.validate()
        if self._app_exit_stack is not None:
            return
        stack = AsyncExitStack()
        await stack.__aenter__()
        self._app_exit_stack = stack
        try:
            for token in self.graph.application_order:
                await self.resolve(token)
        except BaseException:
            await self.shutdown()
            raise

    async def shutdown(self) -> None:
        """Tear down APPLICATION-scoped resources in LIFO order."""
        stack = self._app_exit_stack
        self._app_exit_stack = None
        try:
            if stack is not None:
                await stack.__aexit__(None, None, None)
        finally:
            self._app_singletons.clear()

    async def resolve(
        self,
        token: object,
        *,
        request_scope: RequestScope | None = None,
    ) -> object:
        """Resolve *token* respecting overrides and provider lifetime scope."""
        if token in self._overrides:
            return await self._instantiate_override(
                self._overrides[token],
                request_scope=request_scope,
            )

        spec = self.graph.get(token)
        if spec is None:
            raise MissingProviderError(
                f"No provider registered for dependency token {token_label(token)!r}."
            )

        if spec.scope == Scope.APPLICATION:
            if token in self._app_singletons:
                return self._app_singletons[token]
            instance = await self._instantiate_spec(
                spec,
                exit_stack=self._app_exit_stack,
                request_scope=None,
            )
            self._app_singletons[token] = instance
            return instance

        if spec.scope == Scope.REQUEST:
            if request_scope is None:
                raise DIError(
                    f"Cannot resolve REQUEST-scoped dependency {token_label(token)!r} "
                    "outside an active RequestScope."
                )
            found, cached = request_scope.get_cached(token)
            if found:
                return cached
            instance = await self._instantiate_spec(
                spec,
                exit_stack=request_scope.exit_stack,
                request_scope=request_scope,
            )
            request_scope.set_cached(token, instance)
            return instance

        # Scope.TRANSIENT: always instantiate fresh; bind teardown to active request or app stack.
        target_stack = (
            request_scope.exit_stack if request_scope is not None else self._app_exit_stack
        )
        return await self._instantiate_spec(
            spec,
            exit_stack=target_stack,
            request_scope=request_scope,
        )

    async def _instantiate_spec(
        self,
        spec: ProviderSpec,
        *,
        exit_stack: AsyncExitStack | None,
        request_scope: RequestScope | None,
    ) -> object:
        if spec.kind == "instance":
            return spec.target

        kwargs: dict[str, object] = {}
        for dep in spec.dependencies:
            kwargs[dep.name] = await self.resolve(dep.token, request_scope=request_scope)

        if spec.kind == "class":
            from shetabpy.cache.decorators import (
                get_server_cache_metadata,
                wrap_service_cached_methods,
            )
            from shetabpy.cache.interfaces import CacheBackend, CacheConfig

            cls = cast("Callable[..., object]", spec.target)
            instance = cls(**kwargs)
            if not isinstance(instance, CacheBackend) and any(
                get_server_cache_metadata(v) is not None
                for v in type(instance).__dict__.values()
                if callable(v)
            ):
                backend_spec = self.graph.get(CacheBackend)
                if backend_spec is not None:
                    cache_backend = cast(
                        "CacheBackend",
                        await self.resolve(CacheBackend, request_scope=request_scope),
                    )
                    cfg_spec = self.graph.get(CacheConfig)
                    cache_config = (
                        cast(
                            "CacheConfig",
                            await self.resolve(CacheConfig, request_scope=request_scope),
                        )
                        if cfg_spec is not None
                        else CacheConfig()
                    )
                    wrap_service_cached_methods(instance, cache_backend, cache_config)
            if any(
                get_transactional_metadata(v) is not None
                for v in type(instance).__dict__.values()
                if callable(v)
            ):
                tx_session: object | None = None
                for dep in spec.dependencies:
                    if is_async_session_token(dep.token):
                        tx_session = kwargs.get(dep.name)
                        break
                if tx_session is None:
                    raise DIError(
                        f"@Transactional service {spec.target_qualname!r} requires an "
                        "Inject[AsyncSession] constructor dependency."
                    )
                from shetabpy.database.transactions import wrap_service_transactional_methods

                wrap_service_transactional_methods(instance, cast("AsyncSession", tx_session))
            return instance

        if spec.kind == "sync_factory":
            fn = cast("Callable[..., object]", spec.target)
            return fn(**kwargs)

        if spec.kind == "async_factory":
            fn = cast("Callable[..., Awaitable[object]]", spec.target)
            return await fn(**kwargs)

        if spec.kind == "sync_generator":
            if exit_stack is None:
                raise DIError(
                    f"Generator provider {spec.target_qualname!r} requires an active "
                    "RequestScope or application lifecycle for teardown."
                )
            gen_fn = cast("Callable[..., Generator[object]]", spec.target)

            @contextmanager
            def _sync_cm() -> Generator[object]:
                gen = gen_fn(**kwargs)
                try:
                    value = next(gen)
                except StopIteration as stop_exc:
                    raise DIError(
                        f"Generator provider {spec.target_qualname!r} did not yield a value."
                    ) from stop_exc
                try:
                    yield value
                except BaseException as exc:
                    try:
                        gen.throw(exc)
                    except StopIteration:
                        return
                    else:
                        gen.close()
                        raise
                else:
                    try:
                        next(gen)
                    except StopIteration:
                        pass
                    else:
                        gen.close()

            return exit_stack.enter_context(_sync_cm())

        if spec.kind == "async_generator":
            if exit_stack is None:
                raise DIError(
                    f"Async generator provider {spec.target_qualname!r} requires an active "
                    "RequestScope or application lifecycle for teardown."
                )
            agen_fn = cast("Callable[..., AsyncIterator[object]]", spec.target)

            @asynccontextmanager
            async def _async_cm() -> AsyncGenerator[object]:
                agen = agen_fn(**kwargs)
                try:
                    value = await anext(agen)
                except StopAsyncIteration as stop_exc:
                    raise DIError(
                        f"Async generator provider {spec.target_qualname!r} did not yield a value."
                    ) from stop_exc
                try:
                    yield value
                except BaseException as exc:
                    athrow = getattr(agen, "athrow", None)
                    if callable(athrow):
                        try:
                            await cast("Callable[[BaseException], Awaitable[object]]", athrow)(exc)
                        except StopAsyncIteration:
                            return
                        else:
                            aclose = getattr(agen, "aclose", None)
                            if callable(aclose):
                                await cast("Callable[[], Awaitable[None]]", aclose)()
                            raise
                    raise
                else:
                    try:
                        await anext(agen)
                    except StopAsyncIteration:
                        pass
                    else:
                        aclose = getattr(agen, "aclose", None)
                        if callable(aclose):
                            await cast("Callable[[], Awaitable[None]]", aclose)()

            return await exit_stack.enter_async_context(_async_cm())

        raise DIError(f"Unsupported provider kind {spec.kind!r}.")

    async def _instantiate_override(
        self,
        replacement: object,
        *,
        request_scope: RequestScope | None,
    ) -> object:
        if isinstance(replacement, type):
            spec = inspect_service(replacement)
            return await self._instantiate_spec(
                spec,
                exit_stack=request_scope.exit_stack
                if request_scope is not None
                else self._app_exit_stack,
                request_scope=request_scope,
            )

        if (
            inspect.isfunction(replacement)
            or inspect.iscoroutinefunction(replacement)
            or inspect.isasyncgenfunction(replacement)
            or inspect.isgeneratorfunction(replacement)
        ):
            fn = cast("Callable[..., object]", replacement)
            if inspect.isasyncgenfunction(fn):
                agen_fn = cast("Callable[[], AsyncIterator[object]]", fn)
                target_stack = (
                    request_scope.exit_stack if request_scope is not None else self._app_exit_stack
                )
                if target_stack is None:
                    raise DIError("Async generator override requires an active lifecycle scope.")

                @asynccontextmanager
                async def _override_cm() -> AsyncGenerator[object]:
                    agen = agen_fn()
                    val = await anext(agen)
                    try:
                        yield val
                    finally:
                        with suppress(StopAsyncIteration):
                            await anext(agen)

                return await target_stack.enter_async_context(_override_cm())
            if inspect.iscoroutinefunction(fn):
                return await cast("Callable[[], Awaitable[object]]", fn)()
            return fn()

        return replacement
