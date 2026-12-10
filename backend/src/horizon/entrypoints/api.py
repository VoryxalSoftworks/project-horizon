"""HTTP entrypoint of the `api` runtime role.

Only operational endpoints exist so far. They are what deployments and
Kubernetes probes use to verify a release (see docs/01-architecture/11-infrastructure.md).
"""

import os

from fastapi import FastAPI

from horizon import __version__

app = FastAPI(title="Horizon API", version=__version__, docs_url=None, redoc_url=None)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    """Liveness: the process is up."""
    return {"status": "ok"}


@app.get("/readyz")
def readyz() -> dict[str, str]:
    """Readiness: dependencies will be checked here as they are added."""
    return {"status": "ready"}


@app.get("/version")
def version() -> dict[str, str]:
    """Build identity, used by deployment smoke checks to confirm the rollout."""
    return {
        "version": __version__,
        "commit": os.environ.get("HORIZON_COMMIT", "unknown"),
        "environment": os.environ.get("HORIZON_ENVIRONMENT", "local"),
    }
