# syntax=docker/dockerfile:1.7
# Image for the service of the internal admin console (ADR-0031): the one image that contains `horizon_console`. Its
# own ignore file (console.Dockerfile.dockerignore) lets that package in; every other image is built without it. Built
# once per commit, promoted by digest.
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
# On the loopback address: the nginx in the same pod (console-web.Dockerfile) is the only way to it.
CMD ["uvicorn", "horizon_console.app:app", "--host", "127.0.0.1", "--port", "8000", "--no-server-header", "--no-proxy-headers"]
