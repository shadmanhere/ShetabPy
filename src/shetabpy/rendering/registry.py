"""Instance-scoped registry binding RenderModes to RenderEngine implementations."""

from __future__ import annotations

from shetabpy.core.metadata import VALID_RENDER_MODES, RenderMode
from shetabpy.exceptions import ConfigurationError
from shetabpy.rendering.html import PythonHTMLRenderer
from shetabpy.rendering.types import RenderEngine, RenderingConfig


class RenderRegistry:
    """Instance-scoped registry resolving rendering modes to engines at compile time."""

    def __init__(
        self,
        *,
        config: RenderingConfig | None = None,
        include_defaults: bool = True,
    ) -> None:
        self._config: RenderingConfig = config if config is not None else RenderingConfig()
        self._engines: dict[RenderMode, RenderEngine] = {}
        if include_defaults:
            self.register("python", PythonHTMLRenderer())

    @property
    def config(self) -> RenderingConfig:
        """Return the immutable RenderingConfig associated with this registry."""
        return self._config

    @property
    def default_mode(self) -> RenderMode | None:
        """Return the default RenderMode when routes omit `render=`."""
        return self._config.default_mode

    def register(self, mode: RenderMode, engine: RenderEngine) -> None:
        """Register or replace the RenderEngine for *mode*."""
        if mode not in VALID_RENDER_MODES:
            raise ConfigurationError(
                f"Invalid render mode {mode!r}. Expected one of {sorted(VALID_RENDER_MODES)}."
            )
        if engine.mode != mode:
            raise ConfigurationError(
                f"RenderEngine mode mismatch: expected {mode!r}, got {engine.mode!r}."
            )
        self._engines[mode] = engine

    def get(self, mode: RenderMode) -> RenderEngine | None:
        """Return the registered RenderEngine for *mode*, or None if absent."""
        return self._engines.get(mode)

    def require(self, mode: RenderMode) -> RenderEngine:
        """Return the registered RenderEngine for *mode* or raise ConfigurationError."""
        engine = self._engines.get(mode)
        if engine is None:
            raise ConfigurationError(
                f"No RenderEngine is registered for render mode {mode!r}. "
                "Register an engine on `app.render_registry` or configure the corresponding "
                "rendering extra."
            )
        return engine

    def has(self, mode: RenderMode) -> bool:
        """Return True if a RenderEngine is registered for *mode*."""
        return mode in self._engines

    def is_builtin_python_renderer(self) -> bool:
        """Return True if `"python"` uses the built-in PythonHTMLRenderer fast path."""
        return isinstance(self._engines.get("python"), PythonHTMLRenderer)

    def registered_modes(self) -> tuple[RenderMode, ...]:
        """Return registered RenderModes in deterministic sorted order."""
        return tuple(sorted(self._engines.keys()))


__all__ = ["RenderRegistry"]
