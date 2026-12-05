"""React SSR renderer assembling HTML shells, safe props, and Vite hydration assets."""

from __future__ import annotations

import html
from pathlib import Path

from shetabpy.core.asgi import HTTPScope, Receive, Send, send_html_bytes
from shetabpy.core.metadata import RenderMode
from shetabpy.exceptions import RenderError
from shetabpy.http.response import Response
from shetabpy.rendering.html import safe_json_for_script
from shetabpy.rendering.react.manifest import AssetManifest
from shetabpy.rendering.react.runtime import NodeSSRPool
from shetabpy.rendering.react.types import React, ReactConfig


class ReactRenderer:
    """RenderEngine executing React SSR via NodeSSRPool and emitting hydration HTML."""

    mode: RenderMode = "react"

    def __init__(
        self,
        config: ReactConfig | None = None,
        *,
        pool: NodeSSRPool | None = None,
        manifest: AssetManifest | None = None,
    ) -> None:
        self._config: ReactConfig = config if config is not None else ReactConfig()
        self._pool: NodeSSRPool = pool if pool is not None else NodeSSRPool(self._config)
        self._manifest: AssetManifest | None = manifest

    @property
    def config(self) -> ReactConfig:
        """Return the immutable ReactConfig used by this renderer."""
        return self._config

    @property
    def pool(self) -> NodeSSRPool:
        """Return the NodeSSRPool used by this renderer."""
        return self._pool

    def _get_manifest(self) -> AssetManifest:
        if self._manifest is not None:
            return self._manifest
        if Path(self._config.assets_dir).is_dir():
            self._manifest = AssetManifest.from_assets_dir(self._config.assets_dir)
            return self._manifest
        return AssetManifest()

    def reload_manifest(self) -> None:
        """Clear cached AssetManifest so it reloads on the next request."""
        self._manifest = None

    def build_document(
        self,
        descriptor: React,
        ssr_html: str,
        *,
        location: str = "/",
    ) -> str:
        """Wrap *ssr_html* in a complete HTML5 shell with safe serialized props and Vite tags."""
        manifest = self._get_manifest()
        css_tags, js_tags = manifest.render_tags(
            descriptor.component,
            assets_url_prefix=self._config.assets_url_prefix,
        )
        title = html.escape(descriptor.title or self._config.title, quote=True)
        meta_lines = "\n".join(
            f'  <meta name="{html.escape(k, quote=True)}" content="{html.escape(v, quote=True)}">'
            for k, v in descriptor.meta.items()
        )
        props_json = safe_json_for_script(descriptor.props).value
        router_json = safe_json_for_script(
            {"component": descriptor.component, "location": location}
        ).value

        parts = [
            "<!DOCTYPE html>",
            '<html lang="en">',
            "<head>",
            '  <meta charset="utf-8">',
            '  <meta name="viewport" content="width=device-width, initial-scale=1">',
            f"  <title>{title}</title>",
        ]
        if meta_lines:
            parts.append(meta_lines)
        if css_tags:
            parts.append(css_tags)
        parts.extend(
            [
                "</head>",
                "<body>",
                f'  <div id="root">{ssr_html}</div>',
                f'  <script id="__shetab_props__" type="application/json">{props_json}</script>',
            ]
        )
        if self._config.router:
            parts.append(
                f'  <script id="__shetab_router__" type="application/json">{router_json}</script>'
            )
        if js_tags:
            parts.append(js_tags)
        parts.extend(["</body>", "</html>", ""])
        return "\n".join(parts)

    async def render_to_string(
        self,
        descriptor: React,
        *,
        location: str = "/",
    ) -> str:
        """Run SSR via NodeSSRPool and build the complete HTML document string."""
        ssr_html = await self._pool.render(
            descriptor.component,
            descriptor.props,
            location=location,
        )
        return self.build_document(descriptor, ssr_html, location=location)

    async def render(
        self,
        value: object,
        *,
        scope: HTTPScope,
        receive: Receive,
        send: Send,
        status_code: int,
    ) -> None:
        """Render a React descriptor (or pass through Response) over ASGI."""
        if isinstance(value, Response):
            await value(scope, receive, send)
            return
        if not isinstance(value, React):
            raise RenderError(
                f"Route with render='react' returned unsupported type "
                f"{type(value).__name__!r}. Return React(...) or a Response subclass."
            )

        qs_bytes = scope.get("query_string", b"")
        location = scope["path"]
        if qs_bytes:
            location = f"{location}?{qs_bytes.decode('latin-1')}"

        document = await self.render_to_string(value, location=location)
        resolved_status = value.status_code if value.status_code is not None else status_code
        await send_html_bytes(
            send,
            resolved_status,
            document.encode("utf-8"),
            extra_headers=value.headers.to_asgi(),
        )


__all__ = ["ReactRenderer"]
