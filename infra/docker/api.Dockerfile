# syntax=docker/dockerfile:1.7
# Image for the `api` runtime role, and for the migration Job of every deploy (infra/helm/horizon): it carries
# backend/migrations and the alembic configuration in /app. Built once per commit, promoted by digest.
# Dependencies come only from backend/uv.lock (--locked fails if it is out of date).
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
    HORIZON_COMMIT=${HORIZON_COMMIT} \
    HORIZON_SEMANTIC_MODEL_DIR=/app/semantic-model
RUN useradd --uid 10001 --create-home horizon
COPY --from=build /opt/venv /opt/venv
COPY backend/pyproject.toml /app/pyproject.toml
COPY backend/migrations /app/migrations
# The definitions of the semantic layer: the API does not start without them.
COPY packages/semantic-model /app/semantic-model
USER 10001
EXPOSE 8000
# The largest message of a WebSocket, as horizon.core.http.live says: a larger one is never held in memory.
CMD ["uvicorn", "horizon.entrypoints.api:app", "--host", "0.0.0.0", "--port", "8000", "--ws-max-size", "16384"]
