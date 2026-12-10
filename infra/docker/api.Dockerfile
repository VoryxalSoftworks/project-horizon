# syntax=docker/dockerfile:1.7
# Image for the `api` runtime role. Built once per commit, promoted by digest.
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /usr/local/bin/uv
WORKDIR /app
COPY backend/pyproject.toml ./
COPY backend/src ./src
RUN uv venv /opt/venv && VIRTUAL_ENV=/opt/venv uv pip install --no-cache .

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
CMD ["uvicorn", "horizon.entrypoints.api:app", "--host", "0.0.0.0", "--port", "8000"]
