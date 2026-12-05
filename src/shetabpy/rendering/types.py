"""Core types, protocols, and configuration for ShetabPy's multi-mode rendering."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from shetabpy.core.asgi import HTTPScope, Receive, Send
from shetabpy.core.metadata import HTML_RENDER_MODES, VALID_RENDER_MODES, RenderMode
from shetabpy.exceptions import ConfigurationError


class RenderResult:
    """Base class for non-Response rendering descriptors (e.g., Template, React)."""


class RenderEngine(Protocol):
    """Protocol implemented by pluggable mode-specific rendering engines."""

    @property
    def mode(self) -> RenderMode:
        """Return the RenderMode handled by this engine."""
        ...

    async def render(
        self,
        value: object,
        *,
        scope: HTTPScope,
        receive: Receive,
        send: Send,
        status_code: int,
    ) -> None:
        """Render *value* and transmit the complete ASGI HTTP response."""
        ...


@dataclass(frozen=True, slots=True)
class RenderingConfig:
    """Instance-scoped rendering configuration for a Shetab application."""

    default_mode: RenderMode | None = None

    def __post_init__(self) -> None:
        if self.default_mode is not None and self.default_mode not in VALID_RENDER_MODES:
            raise ConfigurationError(
                f"Invalid default render mode {self.default_mode!r}. "
                f"Expected one of {sorted(VALID_RENDER_MODES)}."
            )


__all__ = [
    "HTML_RENDER_MODES",
    "VALID_RENDER_MODES",
    "RenderEngine",
    "RenderMode",
    "RenderResult",
    "RenderingConfig",
]
