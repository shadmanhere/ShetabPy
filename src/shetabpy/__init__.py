"""ShetabPy — An AOT-first, async-first, strictly typed Python web framework."""

from shetabpy.application import ExceptionHandler, Shetab
from shetabpy.config import Environment, LogFormat, LogLevel, ShetabConfig
from shetabpy.core import (
    AppState,
    HTTPHandler,
    HTTPScope,
    LifespanScope,
    RequestContext,
    get_request_context,
    send_bytes,
    send_json_bytes,
    send_text,
)
from shetabpy.exceptions import (
    ConfigurationError,
    ErrorDetail,
    ErrorResponse,
    HTTPException,
    LifecycleError,
    ShetabError,
    serialize_error,
)

__version__ = "0.1.0"

__all__ = [
    "AppState",
    "ConfigurationError",
    "Environment",
    "ErrorDetail",
    "ErrorResponse",
    "ExceptionHandler",
    "HTTPException",
    "HTTPHandler",
    "HTTPScope",
    "LifecycleError",
    "LifespanScope",
    "LogFormat",
    "LogLevel",
    "RequestContext",
    "Shetab",
    "ShetabConfig",
    "ShetabError",
    "__version__",
    "get_request_context",
    "send_bytes",
    "send_json_bytes",
    "send_text",
    "serialize_error",
]
