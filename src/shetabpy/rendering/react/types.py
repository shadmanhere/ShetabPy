"""Configuration and response descriptor types for React SSR and SSG."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import BaseModel

from shetabpy.exceptions import ConfigurationError, RenderError
from shetabpy.http.headers import MutableHeaders, SameSite, format_set_cookie
from shetabpy.rendering.types import RenderResult


@dataclass(frozen=True, slots=True)
class ReactConfig:
    """Instance-scoped configuration for React/TypeScript bundling and SSR."""

    frontend_dir: str = "frontend"
    pages_dir: str = "frontend/pages"
    assets_url_prefix: str = "/_shetab/assets"
    assets_dir: str = ".shetab/assets"
    ssr_dir: str = ".shetab/ssr"
    ssr_workers: int = 1
    ssr_timeout_seconds: float = 5.0
    node_executable: str = "node"
    title: str = "ShetabPy App"
    file_routing: bool = False
    router: bool = True
    route_prefix: str = ""

    def __post_init__(self) -> None:
        for field_name, val in (
            ("frontend_dir", self.frontend_dir),
            ("pages_dir", self.pages_dir),
            ("assets_dir", self.assets_dir),
            ("ssr_dir", self.ssr_dir),
            ("node_executable", self.node_executable),
        ):
            if not val.strip():
                raise ConfigurationError(f"ReactConfig.{field_name} must not be empty.")
        if not self.assets_url_prefix.startswith("/"):
            raise ConfigurationError("ReactConfig.assets_url_prefix must start with '/'.")
        if self.route_prefix and not self.route_prefix.startswith("/"):
            raise ConfigurationError("ReactConfig.route_prefix must start with '/' when set.")
        if self.ssr_workers < 1:
            raise ConfigurationError("ReactConfig.ssr_workers must be at least 1.")
        if self.ssr_timeout_seconds <= 0:
            raise ConfigurationError("ReactConfig.ssr_timeout_seconds must be positive.")


class React(RenderResult):
    """Rendering descriptor returned by routes using `render='react'`."""

    def __init__(
        self,
        component: str,
        props: Mapping[str, object] | BaseModel | None = None,
        *,
        title: str | None = None,
        meta: Mapping[str, str] | None = None,
        status_code: int | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        if not component.strip():
            raise RenderError("React component name must not be empty.")
        self.component: str = component
        if isinstance(props, BaseModel):
            self.props: dict[str, object] = props.model_dump(mode="json")
        elif props is not None:
            self.props = dict(props)
        else:
            self.props = {}
        self.title: str | None = title
        self.meta: dict[str, str] = dict(meta) if meta is not None else {}
        self.status_code: int | None = status_code
        self.headers: MutableHeaders = MutableHeaders(headers)

    def set_cookie(
        self,
        key: str,
        value: str,
        *,
        max_age: int | None = None,
        path: str = "/",
        domain: str | None = None,
        secure: bool = True,
        httponly: bool = True,
        samesite: SameSite = "lax",
    ) -> None:
        """Append a Set-Cookie header using secure defaults."""
        cookie_line = format_set_cookie(
            key,
            value,
            max_age=max_age,
            path=path,
            domain=domain,
            secure=secure,
            httponly=httponly,
            samesite=samesite,
        )
        self.headers.append("set-cookie", cookie_line)

    def delete_cookie(
        self,
        key: str,
        *,
        path: str = "/",
        domain: str | None = None,
        secure: bool = True,
        httponly: bool = True,
        samesite: SameSite = "lax",
    ) -> None:
        """Expire a cookie by setting Max-Age=0."""
        self.set_cookie(
            key,
            "",
            max_age=0,
            path=path,
            domain=domain,
            secure=secure,
            httponly=httponly,
            samesite=samesite,
        )


__all__ = ["React", "ReactConfig"]
