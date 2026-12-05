"""Jinja2 template response descriptor, configuration, and rendering engine."""

from __future__ import annotations

import asyncio
import importlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from shetabpy.core.asgi import HTTPScope, Receive, Send, send_html_bytes
from shetabpy.core.metadata import RenderMode
from shetabpy.exceptions import ConfigurationError, RenderError
from shetabpy.http.headers import MutableHeaders, SameSite, format_set_cookie
from shetabpy.http.response import Response
from shetabpy.rendering.html import SafeHTML
from shetabpy.rendering.images.helpers import build_image_url, image_tag
from shetabpy.rendering.images.types import ImageConfig, ImageManifest
from shetabpy.rendering.types import RenderResult

if TYPE_CHECKING:
    from jinja2 import BaseLoader, Environment, TemplateError, TemplateNotFound


def import_jinja2() -> None:
    """Ensure jinja2 is installed or raise an actionable ConfigurationError."""
    try:
        importlib.import_module("jinja2")
    except ImportError as exc:
        raise ConfigurationError(
            "Jinja2 template rendering requires the optional 'templates' extra. "
            "Install it with: uv add 'shetabpy[templates]' (or pip install jinja2)."
        ) from exc


@dataclass(frozen=True, slots=True)
class TemplateConfig:
    """Instance-scoped configuration for Jinja2 template discovery and rendering."""

    directories: tuple[str, ...] = ("templates",)
    autoescape: bool = True
    strict_undefined: bool = False
    auto_reload: bool | None = None
    compiled_dir: str | None = None

    def __post_init__(self) -> None:
        if not self.directories:
            raise ConfigurationError("TemplateConfig.directories must contain at least one path.")
        for entry in self.directories:
            if not entry.strip():
                raise ConfigurationError("TemplateConfig.directories entries must not be empty.")
        if self.compiled_dir is not None and not self.compiled_dir.strip():
            raise ConfigurationError("TemplateConfig.compiled_dir must not be empty.")


class Template(RenderResult):
    """Rendering descriptor returned by routes using `render='template'`."""

    def __init__(
        self,
        name: str,
        context: Mapping[str, object] | None = None,
        *,
        status_code: int | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        if not name.strip():
            raise RenderError("Template name must not be empty.")
        self.name: str = name
        self.context: dict[str, object] = dict(context) if context is not None else {}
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


class JinjaTemplateEngine:
    """Jinja2-compatible template RenderEngine supporting dev reload and AOT ModuleLoader."""

    mode: RenderMode = "template"

    def __init__(
        self,
        config: TemplateConfig | None = None,
        *,
        images_config: ImageConfig | None = None,
        image_manifest: ImageManifest | None = None,
    ) -> None:
        import_jinja2()
        try:
            import jinja2
        except ImportError as exc:
            raise ConfigurationError(
                "Jinja2 template rendering requires the optional 'templates' extra. "
                "Install it with: uv add 'shetabpy[templates]' (or pip install jinja2)."
            ) from exc

        self._config: TemplateConfig = config if config is not None else TemplateConfig()
        self._images_config: ImageConfig | None = images_config
        self._image_manifest: ImageManifest | None = image_manifest

        auto_reload = (
            (self._config.compiled_dir is None)
            if self._config.auto_reload is None
            else self._config.auto_reload
        )
        use_compiled = (
            self._config.compiled_dir is not None
            and Path(self._config.compiled_dir).is_dir()
            and not auto_reload
        )
        loader: BaseLoader
        if use_compiled and self._config.compiled_dir is not None:
            importlib.invalidate_caches()
            loader = jinja2.ModuleLoader(str(Path(self._config.compiled_dir).resolve()))
            self._using_compiled: bool = True
        else:
            loader = jinja2.FileSystemLoader(list(self._config.directories))
            self._using_compiled = False

        autoescape_setting = (
            jinja2.select_autoescape(default_for_string=True, default=True)
            if self._config.autoescape
            else False
        )
        undefined_cls = (
            jinja2.StrictUndefined if self._config.strict_undefined else jinja2.Undefined
        )
        self._env: Environment = jinja2.Environment(
            loader=loader,
            autoescape=autoescape_setting,
            undefined=undefined_cls,
            auto_reload=auto_reload,
        )
        effective_img_cfg = (
            self._images_config if self._images_config is not None else ImageConfig()
        )
        effective_manifest = self._image_manifest

        def _shetab_image_global(
            src: str,
            alt: str,
            *,
            width: int | None = None,
            height: int | None = None,
            sizes: str | None = None,
            quality: int | None = None,
            priority: bool = False,
            fill: bool = False,
            placeholder: str = "empty",
            blur_data_url: str | None = None,
            unoptimized: bool | None = None,
            class_name: str | None = None,
        ) -> SafeHTML:
            resolved_placeholder = "blur" if placeholder == "blur" else "empty"
            return image_tag(
                src,
                alt,
                width=width,
                height=height,
                sizes=sizes,
                quality=quality,
                priority=priority,
                fill=fill,
                placeholder=resolved_placeholder,
                blur_data_url=blur_data_url,
                unoptimized=unoptimized,
                class_name=class_name,
                config=effective_img_cfg,
                manifest=effective_manifest,
            )

        def _image_url_global(
            src: str,
            width: int,
            quality: int | None = None,
        ) -> str:
            q = quality if quality is not None else effective_img_cfg.default_quality
            return build_image_url(
                src,
                width=width,
                quality=q,
                endpoint=effective_img_cfg.endpoint,
            )

        self._env.globals["shetab_image"] = _shetab_image_global  # pyright: ignore[reportArgumentType]
        self._env.globals["image_url"] = _image_url_global  # pyright: ignore[reportArgumentType]
        self._template_error_cls: type[TemplateError] = jinja2.TemplateError
        self._template_not_found_cls: type[TemplateNotFound] = jinja2.TemplateNotFound

    @property
    def config(self) -> TemplateConfig:
        """Return the immutable TemplateConfig used by this engine."""
        return self._config

    @property
    def using_precompiled(self) -> bool:
        """Return True if the engine is backed by Jinja2's precompiled ModuleLoader."""
        return self._using_compiled

    def render_to_string(self, template_name: str, context: Mapping[str, object]) -> str:
        """Render *template_name* synchronously with *context* into an HTML string."""
        try:
            tmpl = self._env.get_template(template_name)
            return tmpl.render(dict(context))
        except self._template_not_found_cls as exc:
            raise RenderError(f"Template {template_name!r} was not found.") from exc
        except self._template_error_cls as exc:
            raise RenderError(f"Failed to render template {template_name!r}: {exc}") from exc

    async def render(
        self,
        value: object,
        *,
        scope: HTTPScope,
        receive: Receive,
        send: Send,
        status_code: int,
    ) -> None:
        """Render a Template descriptor (or pass through Response) over ASGI."""
        if isinstance(value, Response):
            await value(scope, receive, send)
            return
        if not isinstance(value, Template):
            raise RenderError(
                f"Route with render='template' returned unsupported type "
                f"{type(value).__name__!r}. Return Template(...) or a Response subclass."
            )

        rendered = await asyncio.to_thread(self.render_to_string, value.name, value.context)
        resolved_status = value.status_code if value.status_code is not None else status_code
        body_bytes = rendered.encode("utf-8")
        await send_html_bytes(
            send,
            resolved_status,
            body_bytes,
            extra_headers=value.headers.to_asgi(),
        )


__all__ = ["JinjaTemplateEngine", "Template", "TemplateConfig"]
