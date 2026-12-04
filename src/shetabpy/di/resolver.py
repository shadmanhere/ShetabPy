"""Compile-time dependency graph construction, cycle checks, and captive detection."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from shetabpy.di.providers import (
    ProviderMetadata,
    ProviderSpec,
    ServiceMetadata,
    inspect_provider,
    inspect_service,
    token_label,
)
from shetabpy.di.scopes import Scope
from shetabpy.exceptions import (
    CaptiveDependencyError,
    CircularDependencyError,
    DuplicateProviderError,
    MissingProviderError,
)


class DependencyGraph:
    """Build-time dependency graph validating providers, cycles, and scope lifetimes."""

    def __init__(self) -> None:
        self._providers: dict[object, ProviderSpec] = {}
        self._validated: bool = False
        self._application_order: tuple[object, ...] = ()

    @property
    def providers(self) -> dict[object, ProviderSpec]:
        """Return a shallow copy of registered ProviderSpecs keyed by token."""
        return dict(self._providers)

    @property
    def is_validated(self) -> bool:
        """Return True if validate() has succeeded."""
        return self._validated

    @property
    def application_order(self) -> tuple[object, ...]:
        """Return topologically sorted APPLICATION-scoped tokens for startup."""
        return self._application_order

    def get(self, token: object) -> ProviderSpec | None:
        """Return the registered ProviderSpec for *token*, or None."""
        return self._providers.get(token)

    def add_spec(self, spec: ProviderSpec) -> None:
        """Register a ProviderSpec, rejecting duplicate tokens."""
        if spec.token in self._providers:
            existing = self._providers[spec.token]
            raise DuplicateProviderError(
                f"Duplicate provider for token {token_label(spec.token)!r}: "
                f"{spec.target_qualname!r} conflicts with {existing.target_qualname!r}."
            )
        self._providers[spec.token] = spec
        self._validated = False

    def add_service(
        self, cls: type[object], metadata: ServiceMetadata | None = None
    ) -> ProviderSpec:
        """Inspect and register a @Service class."""
        spec = inspect_service(cls, metadata)
        self.add_spec(spec)
        return spec

    def add_provider(
        self,
        func: Callable[..., object],
        metadata: ProviderMetadata | None = None,
    ) -> ProviderSpec:
        """Inspect and register a @Provider factory function."""
        spec = inspect_provider(func, metadata)
        self.add_spec(spec)
        return spec

    def add_instance(self, token: object, instance: object, *, replace: bool = False) -> None:
        """Register a pre-built APPLICATION-scoped instance token (e.g. ShetabConfig)."""
        if not replace and token in self._providers:
            existing = self._providers[token]
            raise DuplicateProviderError(
                f"Duplicate provider for token {token_label(token)!r}: "
                f"already provided by {existing.target_qualname!r}."
            )
        self._providers[token] = ProviderSpec(
            token=token,
            scope=Scope.APPLICATION,
            kind="instance",
            target=instance,
            target_module=type(instance).__module__,
            target_qualname=type(instance).__qualname__,
            dependencies=(),
        )
        self._validated = False

    def validate(self, required_tokens: Sequence[object] = ()) -> DependencyGraph:
        """Validate missing providers, dependency cycles, and captive scope violations."""
        # 1. Verify all provider dependencies and external consumer tokens are registered.
        for spec in self._providers.values():
            for dep in spec.dependencies:
                if dep.token not in self._providers:
                    raise MissingProviderError(
                        f"Missing provider for {token_label(dep.token)!r}, required by "
                        f"{spec.target_qualname!r} (parameter {dep.name!r})."
                    )

        for token in required_tokens:
            if token not in self._providers:
                raise MissingProviderError(
                    f"Missing provider for route/controller dependency {token_label(token)!r}."
                )

        # 2. Detect circular dependencies via DFS with deterministic ordering.
        visit_state: dict[object, int] = {}  # 1 = visiting, 2 = visited
        stack: list[object] = []

        def dfs_cycle(token: object) -> None:
            state = visit_state.get(token, 0)
            if state == 2:
                return
            if state == 1:
                cycle_start = stack.index(token)
                cycle_tokens = [*stack[cycle_start:], token]
                rendered = " -> ".join(token_label(t) for t in cycle_tokens)
                raise CircularDependencyError(f"Circular dependency detected: {rendered}")

            visit_state[token] = 1
            stack.append(token)
            spec = self._providers[token]
            for dep in spec.dependencies:
                dfs_cycle(dep.token)
            stack.pop()
            visit_state[token] = 2

        ordered_tokens = sorted(self._providers.keys(), key=token_label)
        for token in ordered_tokens:
            dfs_cycle(token)

        # 3. Detect direct and transitive captive dependencies (APPLICATION -> ... -> REQUEST).
        def find_request_chain(token: object, trail: list[object]) -> list[object] | None:
            spec = self._providers[token]
            if spec.scope == Scope.REQUEST:
                return [*trail, token]
            for dep in spec.dependencies:
                found = find_request_chain(dep.token, [*trail, token])
                if found is not None:
                    return found
            return None

        for token in ordered_tokens:
            spec = self._providers[token]
            if spec.scope == Scope.APPLICATION:
                for dep in spec.dependencies:
                    chain = find_request_chain(dep.token, [token])
                    if chain is not None:
                        rendered_chain = " -> ".join(token_label(t) for t in chain)
                        raise CaptiveDependencyError(
                            f"Captive dependency detected: APPLICATION-scoped "
                            f"{token_label(token)!r} cannot depend on REQUEST-scoped "
                            f"{token_label(chain[-1])!r} ({rendered_chain})."
                        )

        # 4. Compute topological initialization order for APPLICATION-scoped singletons.
        app_order: list[object] = []
        app_seen: set[object] = set()

        def collect_app_order(token: object) -> None:
            if token in app_seen:
                return
            spec = self._providers[token]
            for dep in spec.dependencies:
                collect_app_order(dep.token)
            app_seen.add(token)
            if spec.scope == Scope.APPLICATION:
                app_order.append(token)

        for token in ordered_tokens:
            if self._providers[token].scope == Scope.APPLICATION:
                collect_app_order(token)

        self._application_order = tuple(app_order)
        self._validated = True
        return self
