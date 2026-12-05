"""Next.js-style image optimization engine, helpers, and configuration."""

from shetabpy.rendering.images.helpers import build_image_srcset, build_image_url, image_tag
from shetabpy.rendering.images.optimizer import (
    IMAGE_FILE_EXTENSIONS,
    ImageOptimizerResponder,
    build_image_manifest,
    generate_blur_data_url,
    import_pillow,
    negotiate_output_format,
    optimize_image_bytes,
    resolve_local_image,
    supports_avif,
    supports_webp,
    validate_remote_url,
)
from shetabpy.rendering.images.types import (
    DEFAULT_DEVICE_SIZES,
    DEFAULT_FORMATS,
    DEFAULT_IMAGE_SIZES,
    ImageConfig,
    ImageFormat,
    ImageManifest,
    ImageMetadata,
    RemoteImagePattern,
)

__all__ = [
    "DEFAULT_DEVICE_SIZES",
    "DEFAULT_FORMATS",
    "DEFAULT_IMAGE_SIZES",
    "IMAGE_FILE_EXTENSIONS",
    "ImageConfig",
    "ImageFormat",
    "ImageManifest",
    "ImageMetadata",
    "ImageOptimizerResponder",
    "RemoteImagePattern",
    "build_image_manifest",
    "build_image_srcset",
    "build_image_url",
    "generate_blur_data_url",
    "image_tag",
    "import_pillow",
    "negotiate_output_format",
    "optimize_image_bytes",
    "resolve_local_image",
    "supports_avif",
    "supports_webp",
    "validate_remote_url",
]
