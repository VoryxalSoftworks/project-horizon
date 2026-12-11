# Coding Standards

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-10 |

Standards exist to make code easy to read for the next person. Tools enforce what they can; reviews handle the rest.

---

## 1. General

- English for code, comments, commit messages and technical documentation. User-facing text goes through i18n catalogues.
- Names say what things are in domain language (see the [glossary](../glossary.md)): `plan_version`, `adjustment`, `series_id`. Avoid generic names like `data`, `info`, `manager`.
- No secrets in code, config files or logs. Configuration comes from the environment and Secrets Manager.
- Every log line and span includes tenant context through the shared telemetry helpers. **Never log business values** (quantities, prices, customer names).

## 2. Python (backend, ML)

| Topic | Rule |
|---|---|
| Version | Python 3.13 |
| Tooling | `uv` (deps), `ruff` (lint + format), `mypy --strict` |
| Types | Full annotations; Pydantic v2 models for I/O; `dataclass(frozen=True, slots=True)` for domain value objects |
| Async | FastAPI handlers are `async`; blocking work goes to workers or `run_in_threadpool`. No blocking database driver in async code. |
| Data frames | **Polars** for tabular work in workers and ML; pandas only where a library needs it, converted at the boundary |
| Database | SQLAlchemy 2 Core for queries; every repository method takes a `TenantContext` |
| Errors | Domain errors are typed exceptions mapped to Problem Details in `http/`; never return error codes |
| Temporal | Workflows are deterministic: no I/O, no `datetime.now()`, no randomness in workflow code; activities are idempotent |
| Numerics | Seeds explicit; float64 for planning values; decimal strings for money at API boundaries |
| Docstrings | Required on public functions in `api.py`, explaining intent and invariants, not restating the code |

## 3. TypeScript (web)

| Topic | Rule |
|---|---|
| Compiler | `strict: true`, `noUncheckedIndexedAccess: true` |
| Tooling | ESLint (typescript-eslint, react-hooks, boundaries), Prettier |
| Components | Function components; co-located tests; no business logic in components, it goes in hooks or `lib/` |
| Server state | TanStack Query only; no ad-hoc fetch in components |
| Types | Generated API types are the source; no hand-written duplicates |
| Styling | Design-system tokens; no hard-coded colours or spacing |
| i18n | No string literals in JSX that users see; lint rule enforced |

## 4. SQL

- PostgreSQL: snake_case, plural table names, `id` (UUID v7 or ULID) primary keys, `tenant_id` first column on tenant tables, `created_at` / `updated_at` with time zones, explicit foreign keys and indexes.
- ClickHouse: `ORDER BY` starting with `tenant_id`; `LowCardinality` for enums; parameterised queries only.
- Migrations are reviewed for locking behaviour (no long `ACCESS EXCLUSIVE` locks on large tables; use `CREATE INDEX CONCURRENTLY`).

### Migrations: expand / contract

Every schema change is an Alembic revision in `backend/migrations` ([how to write one](../../backend/migrations/README.md)). A deploy runs the migrations first, then replaces the pods, so for a while the **previous** app version runs against the **new** schema. Every migration must therefore work with both versions.

A change that would break the previous version is split across releases:

1. **Expand.** Add the new shape next to the old one: a new table, a nullable or defaulted column, an index built concurrently. The code in the same release writes both shapes and still reads the old one.
2. **Migrate.** Move the data: the next release reads the new shape, and a backfill job (in batches, outside the migration when the table is large) copies the rest.
3. **Contract.** In a later release, once no running version reads the old shape, drop it.

Never in a single release: drop or rename a table or column the previous version uses, add `NOT NULL` to an existing column without a default, or change a column's type in place.

Each revision has a working `downgrade()`, and CI checks that the latest one reverses (upgrade, downgrade one step, upgrade). Downgrades are for development and for a failed deploy before the contract step. Production is forward-only: a bad migration is fixed by a new one ([data platform §5](../01-architecture/02-data-platform.md#5-postgresql)).

## 5. Go (Bridge Agent)

- Go (current stable), `golangci-lint` with the default linters plus `gosec`.
- No CGO in release builds (static binaries); database drivers are pure Go where possible.
- Structured logging (`slog`); no customer data in logs.

## 6. Documentation

- Architecture changes update the relevant document in `docs/01-architecture` in the same pull request.
- Significant decisions get an ADR ([ADR-0001](../02-adr/0001-record-architecture-decisions.md)).
- Diagrams are Mermaid in Markdown, so they are reviewed like code.
