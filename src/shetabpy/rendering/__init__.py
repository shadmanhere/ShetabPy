"""Multi-mode rendering subsystem for Native Python HTML, Templates, and React SSR/SSG."""

from shetabpy.rendering.html import (
    HTML,
    PythonHTMLRenderer,
    SafeHTML,
    StreamingHTMLResponse,
    dispatch_python_html_result,
    escape_html,
    html_format,
    render_html_error_page,
    safe_html,
    safe_json_for_script,
)
from shetabpy.rendering.react import (
    AssetEntry,
    AssetManifest,
    FrontendBuildResult,
    FrontendBundler,
    NodeSSRPool,
    React,
    ReactConfig,
    ReactRenderer,
    ViteBundler,
)
from shetabpy.rendering.registry import RenderRegistry
from shetabpy.rendering.static import (
    StaticFileResponder,
    StaticMount,
    guess_content_type,
    serve_static_file,
)
from shetabpy.rendering.templates import (
    JinjaTemplateEngine,
    Template,
    TemplateConfig,
)
from shetabpy.rendering.types import (
    HTML_RENDER_MODES,
    VALID_RENDER_MODES,
    RenderEngine,
    RenderingConfig,
    RenderMode,
    RenderResult,
)

__all__ = [
    "HTML",
    "HTML_RENDER_MODES",
    "VALID_RENDER_MODES",
    "AssetEntry",
    "AssetManifest",
    "FrontendBuildResult",
    "FrontendBundler",
    "JinjaTemplateEngine",
    "NodeSSRPool",
    "PythonHTMLRenderer",
    "React",
    "ReactConfig",
    "ReactRenderer",
    "RenderEngine",
    "RenderMode",
    "RenderRegistry",
    "RenderResult",
    "RenderingConfig",
    "SafeHTML",
    "StaticFileResponder",
    "StaticMount",
    "StreamingHTMLResponse",
    "Template",
    "TemplateConfig",
    "ViteBundler",
    "dispatch_python_html_result",
    "escape_html",
    "guess_content_type",
    "html_format",
    "render_html_error_page",
    "safe_html",
    "safe_json_for_script",
    "serve_static_file",
]
