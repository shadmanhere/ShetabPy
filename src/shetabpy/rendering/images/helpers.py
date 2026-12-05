"""Python and Jinja2 HTML helpers for optimized responsive <img> rendering."""

from __future__ import annotations

import html
from collections.abc import Sequence
from typing import Literal
from urllib.parse import quote

from shetabpy.rendering.html import SafeHTML
from shetabpy.rendering.images.types import ImageConfig, ImageManifest


def build_image_url(
    src: str,
    *,
    width: int,
    quality: int = 75,
    endpoint: str = "/_shetab/image",
) -> str:
    """Return an optimization endpoint URL for *src*, *width*, and *quality*."""
    encoded_src = quote(src, safe="/")
    return f"{endpoint}?url={encoded_src}&w={width}&q={quality}"


def build_image_srcset(
    src: str,
    *,
    widths: Sequence[int],
    quality: int = 75,
    endpoint: str = "/_shetab/image",
) -> str:
    """Build a responsive `srcset` attribute string across *widths*."""
    entries = [
        f"{build_image_url(src, width=w, quality=quality, endpoint=endpoint)} {w}w" for w in widths
    ]
    return ", ".join(entries)


def _select_srcset_widths(
    allowed_widths: Sequence[int],
    *,
    target_width: int | None,
) -> tuple[int, ...]:
    if target_width is None:
        return tuple(w for w in allowed_widths if w >= 384)
    upper_bound = target_width * 2
    candidates = tuple(w for w in allowed_widths if w >= target_width and w <= upper_bound)
    if candidates:
        return candidates
    nearest = min(allowed_widths, key=lambda w: abs(w - target_width))
    return (nearest,)


def image_tag(
    src: str,
    alt: str,
    *,
    width: int | None = None,
    height: int | None = None,
    sizes: str | None = None,
    quality: int | None = None,
    priority: bool = False,
    fill: bool = False,
    placeholder: Literal["empty", "blur"] = "empty",
    blur_data_url: str | None = None,
    unoptimized: bool | None = None,
    class_name: str | None = None,
    config: ImageConfig | None = None,
    manifest: ImageManifest | None = None,
) -> SafeHTML:
    """Render an escaped `<img ...>` SafeHTML element wired to ShetabPy's image optimizer."""
    cfg = config if config is not None else ImageConfig()
    resolved_quality = quality if quality is not None else cfg.default_quality
    resolved_unopt = cfg.unoptimized if unoptimized is None else unoptimized

    meta = manifest.get(src) if manifest is not None else None
    resolved_width = width if width is not None else (meta.width if meta is not None else None)
    resolved_height = height
    if resolved_height is None and meta is not None:
        if resolved_width is not None and meta.width > 0:
            resolved_height = max(1, round(meta.height * (resolved_width / meta.width)))
        else:
            resolved_height = meta.height
    resolved_blur = (
        blur_data_url
        if blur_data_url is not None
        else (meta.blur_data_url if meta is not None else None)
    )

    attrs: list[str] = []
    if resolved_unopt or src.startswith("data:"):
        attrs.append(f'src="{html.escape(src, quote=True)}"')
    else:
        widths = _select_srcset_widths(cfg.allowed_widths, target_width=resolved_width)
        fallback_width = widths[-1]
        optimized_src = build_image_url(
            src,
            width=fallback_width,
            quality=resolved_quality,
            endpoint=cfg.endpoint,
        )
        srcset = build_image_srcset(
            src,
            widths=widths,
            quality=resolved_quality,
            endpoint=cfg.endpoint,
        )
        attrs.append(f'src="{html.escape(optimized_src, quote=True)}"')
        attrs.append(f'srcset="{html.escape(srcset, quote=True)}"')

    attrs.append(f'alt="{html.escape(alt, quote=True)}"')
    if sizes is not None:
        attrs.append(f'sizes="{html.escape(sizes, quote=True)}"')
    if not fill:
        if resolved_width is not None:
            attrs.append(f'width="{resolved_width}"')
        if resolved_height is not None:
            attrs.append(f'height="{resolved_height}"')

    if priority:
        attrs.append('loading="eager"')
        attrs.append('fetchpriority="high"')
    else:
        attrs.append('loading="lazy"')
        attrs.append('decoding="async"')

    if class_name:
        attrs.append(f'class="{html.escape(class_name, quote=True)}"')

    style_parts: list[str] = []
    if fill:
        style_parts.append("position:absolute;height:100%;width:100%;inset:0;object-fit:cover")
    if placeholder == "blur" and resolved_blur:
        safe_uri = html.escape(resolved_blur, quote=True)
        style_parts.append(
            f"background-size:cover;background-position:center;background-image:url('{safe_uri}')"
        )
    if style_parts:
        attrs.append(f'style="{";".join(style_parts)}"')

    return SafeHTML(f"<img {' '.join(attrs)} />")


__all__ = ["build_image_srcset", "build_image_url", "image_tag"]
