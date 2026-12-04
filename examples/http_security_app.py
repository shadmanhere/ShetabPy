"""Phase 4 HTTP abstractions, middleware, and security defaults example.

Run directly:
    uv run uvicorn examples.http_security_app:app --reload

Or validate & compile AOT artifacts:
    uv run shetabpy check --scan examples.http_security_app
    uv run shetabpy build --scan examples.http_security_app
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated

from pydantic import BaseModel

from shetabpy import (
    GET,
    POST,
    Cookie,
    CORSConfig,
    Form,
    Header,
    JSONResponse,
    RedirectResponse,
    Request,
    SecurityHeadersConfig,
    Shetab,
    StreamingResponse,
)


class LoginForm(BaseModel):
    username: str


@GET("/inspect")
async def inspect_request(
    request: Request,
    x_trace: Annotated[str | None, Header()] = None,
    session_id: Annotated[str | None, Cookie()] = None,
) -> dict[str, object]:
    return {
        "method": request.method,
        "path": request.path,
        "trace": x_trace,
        "session_id": session_id,
    }


@POST("/login")
async def login(data: Annotated[LoginForm, Form()]) -> JSONResponse:
    resp = JSONResponse({"logged_in": data.username})
    resp.set_cookie("session_id", f"sess-{data.username}")
    return resp


@GET("/docs-redirect")
async def docs_redirect() -> RedirectResponse:
    return RedirectResponse("/inspect", status_code=302)


@GET("/stream")
async def stream_numbers() -> StreamingResponse:
    async def generate() -> AsyncIterator[bytes]:
        for idx in range(3):
            yield f"chunk-{idx}\n".encode()

    return StreamingResponse(generate(), media_type="text/plain; charset=utf-8")


app = Shetab(
    cors=CORSConfig(allow_origins=("https://app.example.com",), allow_credentials=True),
    security_headers=SecurityHeadersConfig(),
)
