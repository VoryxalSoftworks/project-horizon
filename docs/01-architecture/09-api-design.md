# 09 · API Design

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-09 |
| **Related** | [Integrations](03-integrations.md) · [Security](08-multi-tenancy-and-security.md) · [Coding standards](../03-engineering/coding-standards.md) |

One API serves our own web app, customer integrations and partners. **The web app uses no private endpoints that the public API could not expose**, apart from a few UI-only endpoints (such as presence), which are marked internal. This keeps the public API honest and complete.

---

## 1. Style

| Aspect | Decision |
|---|---|
| Protocol | HTTPS, REST, JSON (UTF-8). WebSocket for server-to-client events. |
| Contract | **OpenAPI 3.1**, generated from FastAPI / Pydantic models, committed to the repo and diffed in CI. Breaking changes fail the build unless the API version changes. |
| Base URL | `https://api.{region}.horizon.app/v1` (domain placeholder) |
| Tenancy | Implicit from the token. **Tenant IDs never appear in public URLs.** |
| Naming | Plural nouns, kebab-case paths, snake_case JSON fields |
| IDs | Opaque strings (ULIDs for public resources; internal numeric IDs are not exposed) |
| Time | RFC 3339 UTC timestamps; dates (`YYYY-MM-DD`) for periods; the tenant time zone is applied in the UI |
| Numbers | Quantities as JSON numbers; money as `{ "amount": "1234.56", "currency": "BRL" }` (decimal string) |
| Generated clients | TypeScript client (web app) and Python SDK generated from the OpenAPI spec |

## 2. Resource overview

```
/v1
├── /me
├── /users, /groups, /roles, /api-keys
├── /items, /locations, /customers, /channels, /suppliers
├── /hierarchies/{id}/versions/{v}/nodes
├── /connectors, /connectors/{id}/runs
├── /batches, /batches/{id}/dq-report
├── /forecast-configs, /forecast-runs, /forecast-runs/{id}/series/{series}/explanation
├── /plan-versions
│   ├── /{id}/grid:query            (POST, read-only query)
│   ├── /{id}/adjustments           (POST create, GET list)
│   ├── /{id}/locks, /{id}/comments
│   ├── /{id}:publish               (POST, custom method)
│   └── /{id}/scenarios
├── /sop-cycles, /sop-cycles/{id}/stages, /tasks, /decisions
├── /inventory-policies, /recommendations, /recommendations:bulk-accept
├── /accuracy:query, /fva:query
├── /exports, /imports
├── /webhooks, /webhook-deliveries
└── /jobs/{id}
```

Custom methods use the `:verb` suffix (Google AIP-136 style) for actions that are not CRUD.

## 3. Conventions

### 3.1 Pagination

Cursor-based: `?limit=100&cursor=…`; response includes `next_cursor`. Default limit 100, maximum 1,000. Offset pagination is not offered (unstable under concurrent writes and slow on large tables).

### 3.2 Filtering and sorting

`?filter=` with a small expression language (`status in ('published','frozen') and created_at > '2027-01-01'`), parsed server-side to the query builder. Sorting with `?order_by=created_at desc`. Grid and analytics queries use POST bodies instead, because they are structured documents.

### 3.3 Errors

[RFC 9457 Problem Details](https://www.rfc-editor.org/rfc/rfc9457):

```json
{
  "type": "https://docs.horizon.app/errors/scope-locked",
  "title": "Scope is fully locked",
  "status": 409,
  "detail": "All 214 leaves in the selected scope are locked for 2027-03.",
  "instance": "/v1/plan-versions/pv_01JF…/adjustments",
  "code": "scope_locked",
  "correlation_id": "c_7f3a…"
}
```

### 3.4 Idempotency

All `POST` endpoints that create resources or trigger jobs accept `Idempotency-Key`. Keys are stored for 24 h per tenant; a retry with the same key and body returns the original response; the same key with a different body returns `422`.

### 3.5 Concurrency control

Mutable resources expose `ETag`; updates require `If-Match`. Plan adjustments use the version `seq` instead (append-only, no lost updates).

### 3.6 Long-running operations

Anything that may take more than ~2 s returns `202 Accepted` with a **job**:

```json
{ "job_id": "job_01JF…", "status": "running", "progress": 0.35, "links": { "self": "/v1/jobs/job_01JF…" } }
```

Clients poll `/jobs/{id}` or, better, subscribe to WebSocket / webhook events. Jobs map one to one onto Temporal workflows.

### 3.7 Rate limits

Per API key / user token bucket. Headers: `RateLimit-Limit`, `RateLimit-Remaining`, `RateLimit-Reset` (IETF draft). Defaults: 600 requests / minute per user, 1,200 per API key, lower for expensive endpoints (`grid:query` 120 / minute, exports 10 / minute).

## 4. Bulk data endpoints

The ingestion API is built for volume:

1. `POST /v1/imports` with entity, mode (`full` / `incremental` / `append`), window, format (`parquet`, `csv`, `jsonl`) → returns `import_id` and **pre-signed S3 multipart upload URLs**.
2. The client uploads directly to S3 (no API bottleneck).
3. `POST /v1/imports/{id}:complete` → starts the ingestion workflow → job.

Small pushes (≤ 10,000 rows) can use `POST /v1/imports:inline` with a JSON body.

## 5. Events: WebSocket and webhooks

| Event | Payload highlights |
|---|---|
| `forecast_run.completed` / `.failed` | run_id, config, accuracy summary |
| `batch.committed` / `.quarantined` | batch_id, entity, DQ summary |
| `plan_version.updated` | plan_version_id, seq, affected scope summary |
| `plan_version.published` | plan_version_id, cycle |
| `recommendation.created` | count, total value, link |
| `sop_stage.overdue` | cycle, stage, owners |

- **WebSocket** (`wss://…/v1/events`): authenticated with the access token; clients subscribe to topics they can read (permissions checked at subscription time and per message).
- **Webhooks**: HTTPS endpoints registered per tenant; payloads signed with HMAC-SHA256 (`Horizon-Signature: t=…, v1=…`); at-least-once delivery with exponential backoff for 24 h; delivery log and manual redelivery in the UI. Webhook targets are validated against SSRF (no private IP ranges, DNS re-resolution check).

## 6. Versioning and deprecation

- Major version in the path (`/v1`). Additive changes (new fields, new endpoints, new enum values documented as extensible) do not change the version.
- Breaking changes go to `/v2`, with `/v1` supported for at least **12 months** after `/v2` is generally available.
- Deprecations announced with `Deprecation` and `Sunset` headers and in the changelog.

## 7. Documentation

- Public reference generated from OpenAPI (Redoc / Scalar), with examples in curl, Python and TypeScript.
- Guides: "Load your sales history", "Pull the published plan into your ERP", "React to webhooks".
- A sandbox tenant with sample data for every partner and API customer.
