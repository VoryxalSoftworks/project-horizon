# Coding Standards

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-25 |

Standards exist to make code easy to read for the next person. Tools enforce what they can; reviews handle the rest.

---

## 1. General

- English for code, comments, commit messages and technical documentation. User-facing text goes through i18n catalogues.
- Names say what things are in domain language (see the [glossary](../glossary.md)): `plan_version`, `adjustment`, `series_id`. Avoid generic names like `data`, `info`, `manager`.
- No secrets in code, config files or logs. Configuration comes from the environment and Secrets Manager.
- Every log line and span includes tenant context through the shared telemetry helpers. **Never log business values** (quantities, prices, customer names).

### Engineering and scale

Every plan has a `Scale:` line ([AI workflow §4](ai-workflow.md#4-the-loop)), and every review checks the change against these rules.

1. **Know the size.** Design for the design limit per tenant of the [scale envelope](../01-architecture/00-overview.md#8-scale-envelope), and for many tenants at once.
2. **Everything has a bound.** Lists are read by cursor. Queries, batches, payloads, queues and retries have a limit. The API never loads all of a tenant's data into memory.
3. **The work fits the store.** No query per row. A new PostgreSQL query has an index led by `tenant_id`. Analytics go to ClickHouse, and files to the lake.
4. **Long or heavy work is a workflow** ([Workflows](#workflows-temporal)). Its steps can be repeated, and it goes on after a stop.
5. **One tenant does not slow the others.** Shared work has a cap per tenant.
6. **Things fail.** A call to another system has a timeout. The change says what happens when it fails half-way, or runs twice at once.
7. **Measure, don't guess.** A change on a path with a [time budget](../01-architecture/00-overview.md#11-quality-attributes-in-priority-order) brings a measurement, or names the issue that will measure it.
8. **Simple first.** Clear names, small modules and tests come before cleverness. Add no service, cache or layer for a size that the envelope does not have.

## 2. Python (backend, ML)

| Topic | Rule |
|---|---|
| Version | Python 3.13 |
| Tooling | `uv` (deps), `ruff` (lint + format), `mypy --strict` |
| Types | Full annotations; Pydantic v2 models for I/O; `dataclass(frozen=True, slots=True)` for domain value objects |
| Async | FastAPI handlers are `async`; blocking work goes to workers or `run_in_threadpool`. No blocking database driver in async code. |
| Data frames | **Polars** for tabular work in workers and ML; pandas only where a library needs it, converted at the boundary |
| Database | SQLAlchemy 2 Core for queries; every repository method takes a `TenantContext` |
| Errors | Domain errors are typed `HorizonError` subclasses with a stable `code`, an HTTP `status` and a `title`; never return error codes. `horizon.core.http.problems` turns every error into Problem Details. A new code goes in the table of [09 §3.3](../01-architecture/09-api-design.md#33-errors) in the same PR (a test compares them) |
| HTTP | A module's router is `api_router()` (`horizon.core.http.conventions`): `/v1`, the caller's identity, rate limits. A `POST` declares `Depends(idempotency)` and runs its create through `IdempotentRequest.respond` as the first statement of the create's transaction (a job it starts takes `workflow_key` as its key), or declares `Depends(not_idempotent("reason"))`. A `GET` that lists takes `page_params` and answers a `CursorPage` built with `paginate`. An expensive route declares `openapi_extra=cost(n)`. A route declares the permission it needs with `Depends(require_permission(Permission.X))` (`horizon.core.http.permissions`, the matrix of [security §3](../01-architecture/08-multi-tenancy-and-security.md#3-authorization)), or says why every signed-in user may call it with `Depends(no_permission_needed("reason"))`, and gets its clients from `horizon.core.http.resources` (`Database`, `Lake`, `Workflows`). A route other than a `GET` is marked `@audited("upload.requested")`, with the actions its service records, or `@not_audited("reason")` (`horizon.core.auditing`, [security §10](../01-architecture/08-multi-tenancy-and-security.md#10-audit-log)). `test_the_api_follows_the_conventions` fails a route that misses any of this |
| Cache | Only through `horizon.core.cache`: declare a `CachedResource` (name, type, TTL ≤ 1 h) and read with `TenantCache.get(resource, context, *parts, load=…)`; a write calls `TenantCache.invalidate(resource, context)` after its transaction commits. Other uses of Valkey on the request path send their commands through `horizon.core.valkey.CommandBatcher`, with a budget. Never a Valkey client of your own for cached data, never a key built by hand. Cache only rebuildable values under 256 KiB, and code must behave the same with `HORIZON_CACHE_ENABLED=false` |
| Temporal | Workflows are deterministic: no I/O, no `datetime.now()`, no randomness in workflow code; activities are idempotent. See [Workflows](#workflows-temporal) |
| Numerics | Seeds explicit; float64 for planning values; decimal strings for money at API boundaries |
| Docstrings | Required on public functions in `api.py`, explaining intent and invariants, not restating the code |

### Workflows (Temporal)

Long-running work is a Temporal workflow run by the `worker` role (`horizon.entrypoints.worker`). The conventions live in `horizon.core.workflows.conventions`, and `horizon.core.workflows.sample` shows them end to end.

| Topic | Rule |
|---|---|
| Tenant | Every workflow and activity input subclasses `TenantScoped`, which carries the workflow's signed tenant grant (`horizon.core.grants`); activities pass it on unchanged. The worker's interceptor verifies the grant before every activity and binds the `TenantContext` and the log field, so an activity reads `current_tenant()` and never the input's `tenant_id`, which is an unverified claim ([ADR-0016](../02-adr/0016-tenant-context-and-least-privilege-credentials.md)). An activity whose input is not `TenantScoped`, or whose grant does not verify, fails without retries (`TenantGrantRejected`) |
| Ids | Start workflows with `start_tenant_workflow`, from a verified `TenantContext`: it sets the id `t-<tenant>:<kind>:<key>` and the `TenantId` search attribute, which every namespace registers (type Keyword), and issues the grant for that id. `kind` must be the workflow's type: activities refuse a grant whose id names another type. `key` makes the run unique: a second start with the same key is refused, even after the first ends. Its `ttl` (24 hours by default, at most 7 days) must cover the whole workflow |
| Workflow code | Deterministic: no I/O, clocks, randomness or threads; use `workflow.now()` and activities. Import non-workflow modules inside `workflow.unsafe.imports_passed_through()` |
| Activities | Idempotent, with `ACTIVITY_TIMEOUT` and `RETRY_POLICY` (ten attempts over about four minutes) unless the activity has a reason for others. `async` for I/O; CPU-heavy or blocking work (Polars, model fitting) is a plain `def` activity run on the worker's thread pool, or goes to Ray, never blocking code inside an `async` one, which stalls every activity and heartbeat on that worker. Each is marked `@audited(...)` or `@not_audited("reason")`, as routes are. Errors that retrying cannot fix raise `ApplicationError(non_retryable=True)` |
| Payloads | Small: ids and parameters. Data goes to object storage, and the payload carries its key |
| Task queues | One per kind of workload (`horizon-default` for now); each queue's workflows and activities are listed in `REGISTRY` in `horizon.entrypoints.worker`. A process runs at most `HORIZON_WORKER_MAX_CONCURRENT_ACTIVITIES` and `_WORKFLOW_TASKS` (100 each) at once, sized to its pod; more load means more pods. A queue with heavy activities sets a lower limit in `REGISTRY`: `horizon-ingest` runs 4, since each holds a whole file in memory |
| Shutdown | SIGTERM stops polling and gives running activities `HORIZON_WORKER_SHUTDOWN_SECONDS` (30 s) to finish; Temporal retries any that don't, so activities longer than that heartbeat and are idempotent. The pod's `terminationGracePeriodSeconds` must exceed the shutdown seconds (the worker chart, #90). A second signal exits at once |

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

- PostgreSQL: snake_case, plural table names, `id` (UUID v7 or ULID) primary keys, `tenant_id` first column on tenant tables, `created_at` / `updated_at` with time zones, explicit foreign keys and indexes. Every tenant table has forced RLS and an index led by `tenant_id`: RLS filters every query by it, and without that index each query reads the whole table. `tests/migrations` checks both ([backend/migrations/README.md](../../backend/migrations/README.md#tenant-tables)).
- The tenant is set per transaction only, with `SET LOCAL app.tenant_id` (or `set_config(..., true)`). A session-level `SET` survives the commit, so on a pooled connection the next request would run as that tenant. `horizon.core.unit_of_work.UnitOfWork.transaction(context)` does this; query tenant tables only inside it.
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
