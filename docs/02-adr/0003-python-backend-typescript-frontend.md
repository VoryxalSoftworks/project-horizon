# ADR-0003: Python backend, TypeScript frontend

| | |
|---|---|
| **Status** | Accepted |
| **Date** | 2026-12-09 |
| **Related** | [ADR-0002](0002-modular-monolith.md) · [Frontend](../01-architecture/10-frontend.md) · [Coding standards](../03-engineering/coding-standards.md) |

## Context

The core of the product is numerical: forecasting, reconciliation, optimization, simulation. The best libraries for this (statsforecast, mlforecast, LightGBM, PyTorch, hierarchicalforecast, SciPy, Polars) are in Python. The API layer is mostly I/O-bound (database queries, workflow starts). The frontend is a data-dense SPA.

## Decision

- **Backend: Python 3.13**, FastAPI, Pydantic v2, SQLAlchemy 2 (Core for performance-sensitive queries, ORM where convenient), `uv` for dependency management, `ruff` + `mypy --strict`.
- **Frontend: TypeScript (strict)** with React 19 and Vite.
- **Bridge Agent: Go** ([ADR-0012](0012-bridge-agent-in-go.md)).
- The API contract (OpenAPI) is the boundary between backend and frontend; clients are generated.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| TypeScript / Node backend + Python ML service | Two backend languages; domain models duplicated; extra service boundary ([ADR-0002](0002-modular-monolith.md)) |
| Go or Kotlin backend + Python ML | Better raw API performance, but our hot paths are in ClickHouse and Ray, not in the API process |
| Python full stack (server-rendered UI) | The planning grid needs a rich client; React has the ecosystem |

## Consequences

- Positive: one language for domain and ML; data scientists can read and change production code; large hiring pool for both languages.
- Negative: Python CPU-bound work in the API process is slow, so anything heavy must go to workers, ClickHouse or vectorised libraries (enforced by latency budgets and code review). The GIL limits per-process concurrency; we run several worker processes per pod.
