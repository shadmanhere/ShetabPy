"""Unit tests for structured logging and sensitive field redaction."""

from __future__ import annotations

import io
import json

from shetabpy.config import ShetabConfig
from shetabpy.logging import configure_logging, redact_mapping


def test_redact_mapping_masks_sensitive_keys_recursively() -> None:
    data: dict[str, object] = {
        "username": "alice",
        "password": "secret-value",
        "nested": {
            "api_key": "abc-123",
            "region": "us-east",
        },
        "items": [{"token": "tok-1"}, {"name": "ok"}],
    }
    redacted = redact_mapping(data)
    assert redacted["username"] == "alice"
    assert redacted["password"] == "[REDACTED]"
    assert redacted["nested"] == {"api_key": "[REDACTED]", "region": "us-east"}
    assert redacted["items"] == [{"token": "[REDACTED]"}, {"name": "ok"}]


def test_json_logging_outputs_valid_json_and_redacts_secrets() -> None:
    stream = io.StringIO()
    config = ShetabConfig(log_format="json", log_level="INFO")
    logger = configure_logging(config, logger_name="test.json.logger", stream=stream)

    logger.info(
        "User login",
        extra={"user_id": 42, "authorization": "Bearer xyz", "password": "pw"},
    )

    lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["level"] == "INFO"
    assert parsed["message"] == "User login"
    assert parsed["extra"]["user_id"] == 42
    assert parsed["extra"]["authorization"] == "[REDACTED]"
    assert parsed["extra"]["password"] == "[REDACTED]"


def test_reconfiguring_logger_does_not_duplicate_handlers() -> None:
    stream = io.StringIO()
    config = ShetabConfig(log_format="text", log_level="INFO")
    logger = configure_logging(config, logger_name="test.reconfig.logger", stream=stream)
    logger = configure_logging(config, logger_name="test.reconfig.logger", stream=stream)

    logger.info("single line")
    lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    assert len(lines) == 1
    assert "single line" in lines[0]
