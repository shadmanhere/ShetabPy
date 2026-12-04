# syntax=docker/dockerfile:1

FROM python:3.12-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /uvx /bin/

WORKDIR /app

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
COPY examples ./examples

RUN uv sync --frozen --no-dev
RUN uv run shetabpy build --scan examples.production_app


FROM python:3.12-slim AS runtime

WORKDIR /app

RUN groupadd --system shetab && useradd --system --gid shetab shetab

COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/src /app/src
COPY --from=builder /app/examples /app/examples
COPY --from=builder /app/.shetab /app/.shetab

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    SHETAB_ENVIRONMENT=production \
    SHETAB_HOST=0.0.0.0 \
    SHETAB_PORT=8000 \
    SHETAB_WORKERS=2 \
    SHETAB_LOG_FORMAT=json

USER shetab

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"

CMD ["shetabpy", "start"]
