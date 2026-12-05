"""Unit tests for ImageConfig, negotiation, SSRF/traversal guards, Pillow ops, and helpers."""

from __future__ import annotations

import os
import socket
from io import BytesIO
from pathlib import Path

import pytest
from PIL import ExifTags, Image

from shetabpy import (
    ImageConfig,
    ImageManifest,
    RemoteImagePattern,
    SafeHTML,
    build_image_srcset,
    build_image_url,
    image_tag,
)
from shetabpy.exceptions import ConfigurationError, HTTPException
from shetabpy.rendering.images.optimizer import (
    build_image_manifest,
    generate_blur_data_url,
    negotiate_output_format,
    optimize_image_bytes,
    resolve_local_image,
    validate_remote_url,
)


def _make_png_bytes(width: int, height: int, *, mode: str = "RGB") -> bytes:
    buf = BytesIO()
    color = (40, 120, 220, 180) if mode == "RGBA" else (40, 120, 220)
    with Image.new(mode, (width, height), color=color) as img:
        img.save(buf, format="PNG")
    return buf.getvalue()


def test_image_config_and_remote_pattern_validation() -> None:
    cfg = ImageConfig()
    assert cfg.endpoint == "/_shetab/image"
    assert cfg.allowed_widths == (
        16,
        32,
        48,
        64,
        96,
        128,
        256,
        384,
        640,
        750,
        828,
        1080,
        1200,
        1920,
        2048,
        3840,
    )

    with pytest.raises(ConfigurationError):
        ImageConfig(endpoint="no-slash")
    with pytest.raises(ConfigurationError):
        ImageConfig(default_quality=101)
    with pytest.raises(ConfigurationError):
        ImageConfig(device_sizes=(0,))

    pat = RemoteImagePattern(protocol="https", hostname="*.cdn.example.com", pathname="/assets/**")
    assert pat.matches("https://img.cdn.example.com/assets/2026/hero.png")
    assert not pat.matches("http://img.cdn.example.com/assets/hero.png")
    assert not pat.matches("https://img.cdn.example.com/other/hero.png")
    assert not pat.matches("https://evil.com/assets/hero.png")


def test_format_negotiation_and_local_traversal_guards(tmp_path: Path) -> None:
    cfg = ImageConfig(formats=("image/avif", "image/webp"))
    assert negotiate_output_format("image/avif,image/webp,*/*", "PNG", cfg)[1] in (
        "image/avif",
        "image/webp",
    )
    assert negotiate_output_format("image/webp,*/*", "PNG", cfg) == ("WEBP", "image/webp")
    assert negotiate_output_format("text/html,*/*", "PNG", cfg) == ("PNG", "image/png")

    public_dir = tmp_path / "public"
    (public_dir / "images").mkdir(parents=True)
    secret = tmp_path / "secret.png"
    secret.write_bytes(_make_png_bytes(10, 10))
    valid_img = public_dir / "images" / "logo.png"
    valid_img.write_bytes(_make_png_bytes(10, 10))

    assert resolve_local_image("/images/logo.png", [public_dir]) == valid_img.resolve()
    assert resolve_local_image("/../secret.png", [public_dir]) is None
    assert resolve_local_image("/%2e%2e/secret.png", [public_dir]) is None
    assert resolve_local_image("/images\\logo.png", [public_dir]) is None
    assert resolve_local_image("/images/logo.png\x00.jpg", [public_dir]) is None

    if os.name != "nt":
        sym = public_dir / "images" / "escape.png"
        sym.symlink_to(secret)
        assert resolve_local_image("/images/escape.png", [public_dir]) is None


def test_ssrf_blocks_private_and_loopback_ips(monkeypatch: pytest.MonkeyPatch) -> None:
    patterns = (RemoteImagePattern(hostname="images.example.com"),)

    with pytest.raises(HTTPException) as disallowed:
        validate_remote_url("https://untrusted.attacker.test/a.png", patterns)
    assert disallowed.value.status_code == 400

    def _fake_loopback(*_args: object, **_kwargs: object) -> list[tuple[object, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_loopback)
    with pytest.raises(HTTPException) as loopback_err:
        validate_remote_url("https://images.example.com/a.png", patterns)
    assert loopback_err.value.status_code == 400

    def _fake_metadata(*_args: object, **_kwargs: object) -> list[tuple[object, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_metadata)
    with pytest.raises(HTTPException) as meta_err:
        validate_remote_url("https://images.example.com/a.png", patterns)
    assert meta_err.value.status_code == 400

    def _fake_public(*_args: object, **_kwargs: object) -> list[tuple[object, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_public)
    assert (
        validate_remote_url("https://images.example.com/a.png", patterns)
        == "https://images.example.com/a.png"
    )


def test_pillow_resize_no_upscale_exif_blur_and_manifest(tmp_path: Path) -> None:
    large = _make_png_bytes(1200, 600)
    out_webp, src_fmt = optimize_image_bytes(large, width=640, quality=80, target_pil_format="WEBP")
    assert src_fmt == "PNG"
    with Image.open(BytesIO(out_webp)) as resized:
        assert resized.format == "WEBP"
        assert resized.size == (640, 320)

    # Never upscales beyond source dimensions
    small = _make_png_bytes(300, 150)
    out_small, _ = optimize_image_bytes(small, width=640, quality=80, target_pil_format="WEBP")
    with Image.open(BytesIO(out_small)) as not_upscaled:
        assert not_upscaled.size == (300, 150)

    # RGBA -> RGB conversion for JPEG works cleanly
    rgba = _make_png_bytes(200, 100, mode="RGBA")
    out_jpg, _ = optimize_image_bytes(rgba, width=128, quality=75, target_pil_format="JPEG")
    with Image.open(BytesIO(out_jpg)) as jpg_img:
        assert jpg_img.format == "JPEG"
        assert jpg_img.size == (128, 64)

    # EXIF orientation tag (Orientation=6 swaps portrait/landscape dimensions)
    orient_tag = next(k for k, v in ExifTags.TAGS.items() if v == "Orientation")
    exif = Image.Exif()
    exif[orient_tag] = 6
    exif_buf = BytesIO()
    with Image.new("RGB", (400, 200), color=(255, 0, 0)) as raw_exif_img:
        raw_exif_img.save(exif_buf, format="JPEG", exif=exif.tobytes())
    rotated_bytes, _ = optimize_image_bytes(
        exif_buf.getvalue(),
        width=640,
        quality=80,
        target_pil_format="WEBP",
    )
    with Image.open(BytesIO(rotated_bytes)) as rotated_img:
        assert rotated_img.size == (200, 400)

    # Build image manifest and blur placeholder
    pub = tmp_path / "public"
    (pub / "images").mkdir(parents=True)
    hero_path = pub / "images" / "hero.png"
    hero_path.write_bytes(large)
    blur = generate_blur_data_url(hero_path)
    assert blur.startswith("data:image/")

    manifest = build_image_manifest(
        ImageConfig(source_dirs=(str(pub),)),
        tmp_path / ".shetab",
    )
    entry = manifest.get("/images/hero.png")
    assert entry is not None
    assert (entry.width, entry.height) == (1200, 600)
    assert entry.blur_data_url is not None
    reloaded = ImageManifest.from_file(tmp_path / ".shetab" / "image-manifest.json")
    assert reloaded.get("/images/hero.png") == entry


def test_python_image_tag_and_srcset_escaping(tmp_path: Path) -> None:
    manifest = ImageManifest()
    pub = tmp_path / "public"
    pub.mkdir()
    (pub / "banner.png").write_bytes(_make_png_bytes(1000, 500))
    manifest = build_image_manifest(ImageConfig(source_dirs=(str(pub),)), tmp_path / ".shetab")

    assert (
        build_image_url("/banner.png", width=640, quality=75)
        == "/_shetab/image?url=/banner.png&w=640&q=75"
    )
    assert "640w" in build_image_srcset("/banner.png", widths=[640, 1080])

    tag = image_tag(
        "/banner.png",
        'Unsafe "Alt" <script>',
        width=640,
        sizes="100vw",
        priority=True,
        placeholder="blur",
        manifest=manifest,
    )
    assert isinstance(tag, SafeHTML)
    html_str = tag.value
    assert 'alt="Unsafe &quot;Alt&quot; &lt;script&gt;"' in html_str
    assert 'srcset="' in html_str
    assert 'width="640"' in html_str
    assert 'height="320"' in html_str
    assert 'loading="eager"' in html_str
    assert 'fetchpriority="high"' in html_str
    assert "background-image:url('data:image/" in html_str
