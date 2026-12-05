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
from shetabpy.rendering.registry import RenderRegistry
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
    "PythonHTMLRenderer",
    "RenderEngine",
    "RenderMode",
    "RenderRegistry",
    "RenderResult",
    "RenderingConfig",
    "SafeHTML",
    "StreamingHTMLResponse",
    "dispatch_python_html_result",
    "escape_html",
    "html_format",
    "render_html_error_page",
    "safe_html",
    "safe_json_for_script",
]
