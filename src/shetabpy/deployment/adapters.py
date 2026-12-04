"""Deployment adapters for Persistent Worker and Ephemeral / Serverless execution."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

import uvicorn

from shetabpy.application import Shetab
from shetabpy.config import ShetabConfig
from shetabpy.core.asgi import ASGIApp, ASGIEvent, ASGIHeader, HTTPScope
from shetabpy.exceptions import ConfigurationError

ExecutionMode = Literal["persistent", "ephemeral"]


@dataclass(frozen=True, slots=True)
class RuntimeProfile:
    """Deployment profile settings independent of application business logic."""

    mode: ExecutionMode = "persistent"
    host: str = "127.0.0.1"
    port: int = 8000
    workers: int = 1
    reload: bool = False
    reload_dirs: tuple[str, ...] = ()
    graceful_shutdown_timeout: float = 30.0


def load_compiled_app_from_path(compiled_path: str | Path = ".shetab/compiled_app.py") -> Shetab:
    """Load a Shetab application from a compiled AOT Python file."""
    target_path = Path(compiled_path)
    if not target_path.is_file():
        raise ConfigurationError(
            f"Compiled application artifact {target_path.as_posix()!r} was not found. "
            "Run `shetabpy build` first."
        )

    spec = importlib.util.spec_from_file_location("shetabpy_compiled_runtime", target_path)
    if spec is None or spec.loader is None:
        raise ConfigurationError(
            f"Failed to load compiled application from {target_path.as_posix()!r}."
        )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    app_obj = getattr(module, "app", None)
    if isinstance(app_obj, Shetab):
        return app_obj
    factory = getattr(module, "create_compiled_app", None)
    if callable(factory):
        created = factory()
        if isinstance(created, Shetab):
            return created
    raise ConfigurationError(
        f"Compiled artifact {target_path.as_posix()!r} does not export a Shetab `app`."
    )


def load_compiled_app_from_env() -> Shetab:
    """Factory entrypoint used by multi-worker Uvicorn processes."""
    compiled_path = os.environ.get("SHETAB_COMPILED_APP", ".shetab/compiled_app.py")
    return load_compiled_app_from_path(compiled_path)


class PersistentWorkerAdapter:
    """Runs long-lived single- or multi-worker ASGI processes via Uvicorn."""

    @staticmethod
    def build_uvicorn_kwargs(
        app_target: str | ASGIApp,
        profile: RuntimeProfile,
        config: ShetabConfig,
        *,
        factory: bool = False,
    ) -> dict[str, object]:
        """Validate and construct Uvicorn runtime arguments."""
        if (profile.workers > 1 or profile.reload) and not isinstance(app_target, str):
            raise ConfigurationError(
                "Multi-worker or reload mode requires an import string target (e.g. 'app:app')."
            )
        kwargs: dict[str, object] = {
            "app": app_target,
            "host": profile.host,
            "port": profile.port,
            "workers": profile.workers,
            "reload": profile.reload,
            "log_level": config.log_level.lower(),
            "timeout_graceful_shutdown": int(profile.graceful_shutdown_timeout),
            "factory": factory,
        }
        if profile.reload and profile.reload_dirs:
            kwargs["reload_dirs"] = list(profile.reload_dirs)
        return kwargs

    @classmethod
    def run(
        cls,
        app_target: str | ASGIApp,
        profile: RuntimeProfile,
        config: ShetabConfig | None = None,
        *,
        factory: bool = False,
    ) -> None:
        """Start Uvicorn with the resolved runtime profile and config."""
        resolved_cfg = config if config is not None else ShetabConfig()
        cls.build_uvicorn_kwargs(app_target, profile, resolved_cfg, factory=factory)
        uvicorn.run(
            cast("str", app_target),
            host=profile.host,
            port=profile.port,
            workers=profile.workers,
            reload=profile.reload,
            reload_dirs=list(profile.reload_dirs)
            if profile.reload and profile.reload_dirs
            else None,
            log_level=resolved_cfg.log_level.lower(),
            timeout_graceful_shutdown=int(profile.graceful_shutdown_timeout),
            factory=factory,
        )


class EphemeralAdapter:
    """Executes the same Shetab ASGI app in cold-start / request-isolated mode."""

    def __init__(self, app_or_factory: Shetab | Callable[[], Shetab]) -> None:
        self._app_or_factory = app_or_factory

    def _resolve_app(self) -> Shetab:
        if isinstance(self._app_or_factory, Shetab):
            return self._app_or_factory
        return self._app_or_factory()

    async def handle_asgi_request(
        self,
        scope: HTTPScope,
        body: bytes = b"",
        *,
        teardown: bool = True,
    ) -> tuple[int, list[ASGIHeader], bytes]:
        """Run a single request through startup -> HTTP dispatch -> optional shutdown."""
        app = self._resolve_app()
        status_code = 500
        response_headers: list[ASGIHeader] = []
        body_chunks: list[bytes] = []
        request_sent = False

        async def receive() -> ASGIEvent:
            nonlocal request_sent
            if request_sent:
                return {"type": "http.disconnect"}
            request_sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message: dict[str, object]) -> None:
            nonlocal status_code, response_headers
            msg_type = message.get("type")
            if msg_type == "http.response.start":
                status_code = cast("int", message.get("status", 500))
                response_headers = list(cast("list[ASGIHeader]", message.get("headers", [])))
            elif msg_type == "http.response.body":
                chunk = message.get("body", b"")
                if isinstance(chunk, bytes) and chunk:
                    body_chunks.append(chunk)

        await app.startup()
        try:
            await app(scope, receive, send)
        finally:
            if teardown:
                await app.shutdown()

        return (status_code, response_headers, b"".join(body_chunks))

    async def handle_http_event(
        self,
        event: Mapping[str, object],
        *,
        teardown: bool = True,
    ) -> dict[str, object]:
        """Translate a serverless HTTP event (API Gateway v2 style) to ASGI and back."""
        req_ctx = cast("Mapping[str, object]", event.get("requestContext", {}))
        http_ctx = cast("Mapping[str, object]", req_ctx.get("http", {}))

        method = str(http_ctx.get("method") or event.get("httpMethod") or "GET").upper()
        path = str(event.get("rawPath") or event.get("path") or "/")
        raw_qs = str(event.get("rawQueryString") or "")

        raw_headers = cast("Mapping[str, object]", event.get("headers") or {})
        asgi_headers: list[ASGIHeader] = [
            (str(k).lower().encode("latin-1"), str(v).encode("latin-1"))
            for k, v in raw_headers.items()
        ]

        raw_body = event.get("body")
        is_b64 = bool(event.get("isBase64Encoded", False))
        if isinstance(raw_body, str):
            body_bytes = base64.b64decode(raw_body) if is_b64 else raw_body.encode("utf-8")
        elif isinstance(raw_body, bytes):
            body_bytes = raw_body
        else:
            body_bytes = b""

        scope: HTTPScope = {
            "type": "http",
            "http_version": "1.1",
            "method": method,
            "scheme": "https",
            "path": path,
            "query_string": raw_qs.encode("latin-1"),
            "headers": tuple(asgi_headers),
        }

        status_code, resp_headers, resp_body = await self.handle_asgi_request(
            scope,
            body_bytes,
            teardown=teardown,
        )
        headers_dict = {k.decode("latin-1"): v.decode("latin-1") for k, v in resp_headers}
        return {
            "statusCode": status_code,
            "headers": headers_dict,
            "body": resp_body.decode("utf-8", errors="replace"),
            "isBase64Encoded": False,
        }

    def invoke_event(
        self,
        event: Mapping[str, object],
        *,
        teardown: bool = True,
    ) -> dict[str, object]:
        """Synchronously execute an ephemeral HTTP event invocation."""
        return asyncio.run(self.handle_http_event(event, teardown=teardown))
