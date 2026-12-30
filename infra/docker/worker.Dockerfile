# syntax=docker/dockerfile:1.7
# Image for the `worker` runtime role: the API's dependencies plus the `ml` group (numpy, polars, statsforecast,
# LightGBM, xlsxwriter), which the forecast, compute, export and projection queues import, and the `foundation` group
# (PyTorch for the CPU, about 250 MB to download), which the compute queue alone loads. One process per task queue:
#   python -m horizon.entrypoints.worker --task-queue <queue>
# Dependencies come only from backend/uv.lock (--locked fails if it is out of date).
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=hardlink \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --locked --no-dev --group ml --group foundation --no-install-project
COPY backend/src ./src
RUN uv sync --locked --no-dev --group ml --group foundation --no-editable
# The sample data of a trial tenant (horizon.modules.trials): synthetic, up to the Monday of the week of the build. A
# cached layer keeps the week it was made in.
RUN monday=$(date -u -d "$(( $(date -u +%u) - 1 )) days ago" +%F) \
    && /opt/venv/bin/python -m horizon.synthetic --profile sample --until "$monday" --out /tmp/sample \
    && mkdir /sample && cp /tmp/sample/canonical/*.parquet /sample/ && chmod -R a+rX /sample

FROM python:3.12-slim
ARG HORIZON_COMMIT=unknown
# The root filesystem is read-only in the cluster: numba's compiled-function cache goes to the /tmp volume.
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NUMBA_CACHE_DIR=/tmp/numba \
    HORIZON_SAMPLE_DATA_DIR=/opt/sample \
    HORIZON_COMMIT=${HORIZON_COMMIT}
# LightGBM's wheel loads the system's OpenMP library, which the slim image does not have.
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 && rm -rf /var/lib/apt/lists/*
RUN useradd --uid 10001 --create-home horizon
COPY --from=build /opt/venv /opt/venv
COPY --from=build /sample /opt/sample
USER 10001
ENTRYPOINT ["python", "-m", "horizon.entrypoints.worker"]
CMD ["--task-queue", "horizon-default"]
