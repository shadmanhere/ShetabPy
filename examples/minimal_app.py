"""Minimal Phase 1 runnable ASGI application example.

Run with:
    uv run uvicorn examples.minimal_app:app --reload
"""

from __future__ import annotations

import json

from shetabpy import (
    HTTPException,
    HTTPScope,
    Shetab,
    ShetabConfig,
    get_request_context,
    send_json_bytes,
)
from shetabpy.core import Receive, Send

app = Shetab(config=ShetabConfig(app_name="MinimalShetabExample", log_format="text"))


@app.on_startup
async def on_startup() -> None:
    app.state.set("greeting", "Hello from ShetabPy Phase 1")
    app.logger.info("Application started")


@app.on_shutdown
async def on_shutdown() -> None:
    app.state.clear()
    app.logger.info("Application stopped")


async def handle_request(scope: HTTPScope, receive: Receive, send: Send) -> None:
    del receive
    path = scope["path"]
    if path == "/":
        ctx = get_request_context()
        payload = {
            "message": app.state.get("greeting", "Hello"),
            "request_id": ctx.request_id if ctx is not None else None,
        }
        await send_json_bytes(send, 200, json.dumps(payload).encode("utf-8"))
        return

    raise HTTPException(status_code=404, detail=f"Route {path!r} not found", error_code="not_found")


app.set_http_handler(handle_request)
