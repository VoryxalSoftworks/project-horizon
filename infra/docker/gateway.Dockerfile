# syntax=docker/dockerfile:1.7
# Image for the ingestion gateway (ADR-0014): the one service Bridge Agents reach. Built once per commit, promoted
# by digest. The same locked backend package as the api, but this image runs only `horizon_gateway.app`, which
# imports nothing beyond horizon.core and the ingestion module's contract (import-linter).
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=hardlink \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY backend/src ./src
RUN uv sync --locked --no-dev --no-editable

FROM python:3.12-slim
ARG HORIZON_COMMIT=unknown
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HORIZON_COMMIT=${HORIZON_COMMIT}
RUN useradd --uid 10001 --create-home horizon
COPY --from=build /opt/venv /opt/venv
USER 10001
EXPOSE 8000
CMD ["uvicorn", "horizon_gateway.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-server-header"]
