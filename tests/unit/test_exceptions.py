"""Unit tests for exception serialization and custom exception handler MRO dispatch."""

from __future__ import annotations

import json

from shetabpy import ErrorResponse, HTTPException, HTTPScope, Shetab, ShetabConfig, serialize_error
from shetabpy.core.asgi import Receive, Send, send_json_bytes


def test_serialize_error_omits_none_fields() -> None:
    raw = serialize_error(404, "Not Found", code="not_found")
    parsed = json.loads(raw.decode("utf-8"))
    assert parsed == {
        "error": {
            "status": 404,
            "message": "Not Found",
            "code": "not_found",
        }
    }


async def test_custom_exception_handler_uses_mro_resolution() -> None:
    class BaseDomainError(Exception):
        pass

    class SpecificDomainError(BaseDomainError):
        pass

    app = Shetab()

    @app.exception_handler(BaseDomainError)
    async def handle_domain_error(
        scope: HTTPScope,
        exc: BaseDomainError,
        send: Send,
    ) -> None:
        del scope
        payload = serialize_error(422, str(exc), code="domain_error")
        await send_json_bytes(send, 422, payload)

    async def handler(scope: HTTPScope, receive: Receive, send: Send) -> None:
        del scope, receive, send
        raise SpecificDomainError("invalid domain state")

    app.set_http_handler(handler)

    sent: list[dict[str, object]] = []

    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    scope: HTTPScope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": "/domain",
        "query_string": b"",
        "headers": (),
    }
    await app(scope, receive, send)

    assert sent[0]["status"] == 422
    body = sent[1]["body"]
    assert isinstance(body, bytes)
    assert json.loads(body)["error"]["code"] == "domain_error"


async def test_production_masks_internal_exception_details() -> None:
    async def boom_handler(scope: HTTPScope, receive: Receive, send: Send) -> None:
        del scope, receive, send
        raise RuntimeError("database password leaked")

    prod_app = Shetab(
        config=ShetabConfig(environment="production", debug=True),
        http_handler=boom_handler,
    )
    debug_app = Shetab(
        config=ShetabConfig(environment="development", debug=True),
        http_handler=boom_handler,
    )

    async def invoke(target: Shetab) -> ErrorResponse:
        sent: list[dict[str, object]] = []

        async def receive() -> dict[str, object]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, object]) -> None:
            sent.append(message)

        scope: HTTPScope = {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "path": "/boom",
            "query_string": b"",
            "headers": (),
        }
        await target(scope, receive, send)
        body = sent[1]["body"]
        assert isinstance(body, bytes)
        return ErrorResponse.model_validate_json(body)

    prod_payload = await invoke(prod_app)
    debug_payload = await invoke(debug_app)

    assert prod_payload.error.debug_detail is None
    assert debug_payload.error.debug_detail is not None
    assert "database password leaked" in debug_payload.error.debug_detail


def test_http_exception_copies_headers() -> None:
    headers = {"X-Test": "1"}
    exc = HTTPException(400, "Bad Request", headers=headers)
    headers["X-Test"] = "2"
    assert exc.headers == {"X-Test": "1"}
