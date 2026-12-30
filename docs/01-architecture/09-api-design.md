# 09 · API Design

|                   |                                                                                                                                               |
| ----------------- | --------------------------------------------------------------------------------------------------------------------------------------------- |
| **Status**        | Accepted                                                                                                                                      |
| **Last reviewed** | 2026-12-29                                                                                                                                    |
| **Related**       | [Integrations](03-integrations.md) · [Security](08-multi-tenancy-and-security.md) · [Coding standards](../03-engineering/coding-standards.md) |

One API serves our own web app, customer integrations and partners. **The web app uses no private endpoints that the public API could not expose**, apart from a few UI-only endpoints (such as presence), which are marked internal. This keeps the public API honest and complete.

---

## 1. Style

| Aspect            | Decision                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| ----------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Protocol          | HTTPS, REST, JSON (UTF-8). WebSocket for server-to-client events.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| Contract          | **OpenAPI 3.1**, generated from FastAPI / Pydantic models, committed to the repo ([`api/openapi.yaml`](../../api/openapi.yaml)) and diffed in CI. Each operation names the permission it needs (`x-permission`). Breaking changes fail the build unless the API version changes. Only then does a pull request move it: the minor number of `__version__` in `backend/src/horizon/__init__.py`, the one place it is written, and `api/openapi.yaml` is generated again. A new field in an answer counts as a breaking change, since the contract allows no field that it does not name. New routes and optional parameters do not, and keep the version, so that open pull requests do not conflict on it; `GET /version` also names the commit |
| Base URL          | `https://api.{region}.horizon.app/v1` (domain placeholder)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| Tenancy           | Implicit from the token. **Tenant IDs never appear in public URLs.**                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| Naming            | Plural nouns, kebab-case paths, snake_case JSON fields                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| IDs               | Opaque strings (ULIDs for public resources; internal numeric IDs are not exposed)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| Time              | RFC 3339 UTC timestamps; dates (`YYYY-MM-DD`) for periods; the tenant time zone is applied in the UI                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| Numbers           | Quantities as JSON numbers; money as `{ "amount": "1234.56", "currency": "BRL" }` (decimal string)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| Generated clients | TypeScript client (web app) and Python SDK generated from the OpenAPI spec                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |

## 2. Resource overview

```
/v1
├── /me, /me/locale (PUT), /feature-flags, /feature-flags/{key}
├── /me/notification-preferences     (GET, PUT)
├── /notifications, /notifications/unread-count, /notifications/{id}:read, /notifications:read-all
├── /invitations, /invitations:accept (POST)
├── /members, /members/{id}           (GET, DELETE; PUT /members/{id}/roles), /member-changes/{id}
├── /support-accesses                (GET list, tenant admins; /{id}:approve, :decline, :end)
├── /groups, /api-keys
├── /scim/v2/Users, /scim/v2/Users/{id}  (SCIM 2.0, for a company's directory)
├── /items, /locations, /customers, /channels      (GET, POST; /{id}: GET, PUT, DELETE; /{id}/versions)
├── /suppliers
├── /hierarchies, /hierarchies/{hierarchy}/versions (GET, POST)
│   └── /{v}, /{v}/nodes, /{v}/leaves
├── /connectors, /connectors/{id}/runs
├── /agents                         (GET list; POST, tenant admins: a Bridge Agent and its one-time enrolment code)
│   └── /{id}:revoke                (POST, tenant admins)
├── /source-mappings                (GET list; POST, tenant admins: which table feeds which dataset, 03 §3.4)
│   └── /{id}/versions (GET, POST), /{id}/versions/{version}:approve, /{id}:pause
├── /agent-plan-key                 (GET, the fingerprint of the key that signs job plans)
├── /datasets, /uploads, /uploads/{id}:complete, /uploads/{id}/mappings/{dataset}, /uploads/{id}:ingest
├── /batches/{id}, /batches/{id}/dq-report, /batches/{id}/dq-report/series
├── /demand-snapshots/{id}/rows, /inventory-snapshots
├── /dq-settings, /data-readiness
├── /forecast-configs, /forecast-runs, /forecast-runs/{id}/series/{series}, …/explanation
│   └── /{id}/inventory-policies, /{id}/inventory-health, /{id}/inventory-health/item-locations
├── /forecast-schedules/{scope}     (PUT, GET list, DELETE)
├── /plan-versions                  (POST, GET list; /{id}: GET)
│   ├── /{id}/grid:query            (POST, read-only query)
│   ├── /{id}/grid:ranges           (POST, read-only query)
│   ├── /{id}/adjustments           (POST create, GET list)
│   ├── /{id}/carried-adjustments   (GET, report on the edits of a copy)
│   ├── /{id}/exports               (POST)
│   ├── /{id}/locks, /{id}/comments
│   ├── /{id}/demand-review         (PUT, GET; :sign-off)
│   ├── /{id}/fva                   (GET)
│   ├── /{id}:copy                  (POST, a new version with its edits)
│   ├── /{id}:submit, :reopen, :publish, :freeze (POST, custom methods)
│   └── /{id}/scenarios
├── /sop-cycles                       (:cancel), /sop-cycles/{id}/plan, …/stages/{stage} (:complete, :reopen), …/tasks (:complete, :reopen, :cancel)
├── /decisions
├── /inventory/segmentation-settings, /inventory/policy-defaults, /inventory/policies, /inventory/replenishment-settings
├── /policy-simulations, /policy-simulations/{id}
├── /replenishment-calculations, /replenishment-calculations/{id}
├── /recommendations             (GET; :accept, :reject, :reopen), /recommendations/{id}/quantity
├── /purchase-releases, /purchase-releases/{id}, /{id}/lines, /{id}/exports
├── /accuracy:query
├── /metrics:query                  (POST, read-only query of the semantic layer)
├── /exports, /imports
├── /webhooks, /webhooks/{id}          (POST, GET list; GET, DELETE; /{id}:rotate-secret, /{id}:enable)
├── /webhook-deliveries              (GET list)
├── /invoices, /invoices/{id}       (GET list by month, GET with its lines; tenant admins)
├── /audit-events                   (GET, tenant admins)
└── /jobs/{id}
```

`GET /v1/me` answers who is signed in: the user id, their display name, the active tenant (id and name), their roles and the permissions those roles grant ([security §3](08-multi-tenancy-and-security.md#3-authorization)). It needs only a valid access token, whatever the roles. The name comes from the token, which carries it only when the web app signs in with the `profile` scope; without it, `display_name` is null. The answer describes only the token's user in the token's tenant, and is `404 tenant_not_found` when that tenant has no record. `locale` is the language the user chose in this tenant (`pt-BR`, `en` or `es-419`), null until they choose one. `PUT /v1/me/locale` with `{"locale": "en"}` saves it. It takes no user id: the user and the tenant are the token's. An API key has no language: its `locale` is null and the `PUT` answers `403 forbidden`.

`GET /v1/notifications` lists the signed-in user's notifications in their active tenant, the newest first (`?unread=true` for the unread ones): the forecast runs they started or scheduled that finished (`run_completed`) or failed (`run_failed`), the comments on plans that mention or answer them, a deadline of theirs in an S&OP cycle or a demand review that is a day away or has passed (`deadline_soon`, `deadline_passed`) and, for tenant admins, a certificate or client secret of the organization's sign-in that ends (`sso_ending`), support access that is asked for or approved (`support_requested`, `support_opened`) and, for supply planners, new urgent purchase suggestions (`urgent_purchases`), for 90 days ([security §9.1](08-multi-tenancy-and-security.md#91-notifications)). `GET /v1/notifications/unread-count` counts the unread ones. `POST /v1/notifications/{id}:read` and `POST /v1/notifications:read-all` mark them read and answer `204`, also when they were read. `GET` and `PUT /v1/me/notification-preferences` say where the user wants each kind, `in_app` and by `mail`. A `PUT` leaves a kind it does not name as it is, and changes nothing that happened before. All need only a valid access token, take no user id, and answer `403 forbidden` to an API key.

`GET /v1/feature-flags` answers every feature flag and whether it is on for the caller's tenant, for any role; the web app reads it at boot. `PUT /v1/feature-flags/{key}` with `{"enabled": true|false}` is a tenant admin's choice, only for a flag defined as a tenant's choice (`409 flag_not_tenant_choice` for one set per environment, or while the Horizon team decides it for the tenant; `404 flag_not_found` for an unknown key), and is audited as `feature_flag.changed` with the new state and the choice it replaces (`default` when the tenant had made none). How flags are defined: [development workflow §1](../03-engineering/development-workflow.md).

Custom methods use the `:verb` suffix (Google AIP-136 style) for actions that are not CRUD.

### The internal admin console

A service of its own, for the Horizon team only ([ADR-0031](../02-adr/0031-platform-admins-and-the-admin-console.md)). It is not part of the API or of its contract, and follows the same conventions for errors, pages and `If-Match`. Its own contract is `api/console.openapi.yaml`, from `python -m horizon_console.openapi`; a test fails while it differs from the service. Only [its app](10-frontend.md#22-the-internal-admin-console) reads it, and both ship from the same commit, so it has no version and no check for breaking changes.

```
/console/v1
├── /plans                          (GET: each plan and its limits)
├── /tenant-requests                (GET list, the newest first; POST: ask for a tenant)
│   └── /{id}                       (GET: how the request goes, and why it failed)
├── /tenants                        (GET list by slug; ?slug= for the start of one)
└── /tenants/{id}                   (GET: plan, limits, this month's usage; its ETag is the plan's version)
    ├── /plan                       (PUT, If-Match: plan and limits; a limit of null is the plan's)
    ├── /feature-flags              (GET: every flag, whether it is on, who decided it, and the version of the platform's decision)
    │   └── /{key}                  (PUT, If-Match: on, off, or null to give the decision back)
    └── /support-accesses           (GET list, POST: ask, with a reason and hours; /{id}: GET, :end)
        └── /{id}/forecast-runs, /{id}/forecast-runs/{run}, /{id}/data-loads, /{id}/quality-reports/{batch}
```

The reads under a support access ([security §2.3](08-multi-tenancy-and-security.md#23-support-access)) are the only ones that show a tenant's data. Each is a `GET` that first writes the read into the tenant's log, and answers `409 support_access_wrong_state` unless the caller's own access is open.

**Feature flags of a tenant** (#549). The platform's decision wins over the tenant's choice, and that over the environment's default (`decide` in `tenancy/domain/flags.py`, which the API, the workers and the console all use). It holds for any flag, also one that a tenant may not choose. A tenant's own choice is never changed: it holds again once the decision is given back. The change is `platform_flag.changed` in the tenant's log, with the decision it replaced. A decision's version never starts again, so one that was given back is not the same as none.

The API and the workers follow a decision within 60 seconds. The console holds no credential of the cache and cannot drop the API's cached answer, so the API keeps it for 25 s: with the cache's jitter and the 30 s that this read may take at most, that stays under 60. Workers ask the database each time, and so does the API while the cache is down.

**Asking for a tenant** (#550). `POST /console/v1/tenant-requests` with `{slug, name}` answers `202` with the request; the provisioner creates the tenant ([security §4.5](08-multi-tenancy-and-security.md#45-creating-a-tenant-from-the-admin-console)). It takes no `Idempotency-Key`, because it needs none: the same slug and name answer the request that goes on. After one that failed they make a new request, which completes the same tenant. A slug that a tenant has is `409 tenant_slug_taken`, one that is asked for with another name `409 tenant_request_open`, and the 21st request that would wait `409 tenant_requests_full`. A request is `waiting`, `creating`, `done` or `failed`, with a `reason` from a fixed list; no message of another system is in it. `tenant_id` can be there before `done`: the tenant exists and is not complete yet. `late` says that a request has been due for 5 minutes and nobody works on it, and `repeated_by` names the last request for the same tenant when it is a later one.

## 3. Conventions

### 3.1 Pagination

Cursor-based: `?limit=100&cursor=…`; the response is `{items, next_cursor}`, with `next_cursor` null on the last page. Default limit 100, maximum 1,000. Offset pagination is not offered (unstable under concurrent writes and slow on large tables), except by SCIM, whose protocol has no other: its list has at most 10,000 people and 200 a page.

Pages are keyset pages over a unique, non-null key, backed by an index that leads with `tenant_id` (`horizon.core.http.pagination`). The cursor is opaque: it holds the last row's key and a digest of the query (endpoint, filter, order). It is not signed, since RLS limits it to the caller's tenant whatever it holds; a malformed cursor, or one from another query, is `400 invalid_cursor`. A `GET` that lists answers a `CursorPage`, and a test fails a route that returns a bare list.

### 3.2 Filtering and sorting

`?filter=` with a small expression language (`status in ('published','frozen') and created_at > '2027-01-01'`), parsed server-side to the query builder. Sorting with `?order_by=created_at desc`. Grid and analytics queries use POST bodies instead, because they are structured documents.

### 3.3 Errors

[RFC 9457 Problem Details](https://www.rfc-editor.org/rfc/rfc9457):

```json
{
  "type": "https://docs.horizon.app/errors/scope-locked",
  "title": "The scope is locked",
  "status": 409,
  "detail": "every cell of this scope is locked in these periods",
  "instance": "/v1/plan-versions/pv_01JF…/adjustments",
  "code": "scope_locked",
  "correlation_id": "c_7f3a…"
}
```

Every error response is `application/problem+json` (`horizon.core.http.problems`). `correlation_id` is the request id (`X-Request-ID`), also in logs and traces. `instance` is the path without its query. Nothing the caller sent is echoed: `422 validation_failed` adds `errors`, a list of `{location, type}` (the field path and the error type, never the value), and a `5xx` answers with its title only, its message staying in the logs.

The contract declares them (`horizon.core.http.contract`). Each `/v1` operation lists one `application/problem+json` response per status, whose `code` is an enum of the codes that can answer it. Those codes come from the operation's dependencies (identity, rate limits, roles, idempotency, pages, workflows, the database's tenant context) and from the route's own `raises(...)`. Its `adds` declares the members that an error adds to its problem, as `recommendations` of `409 recommendation_changed`; they are optional, since another code of the same status does not have them. Every operation lists `413` too, since the body limit reads the declared length of any request. Every `/v1` operation also declares the bearer token (`bearerAuth`). FastAPI's default `422` shape is not in the contract, since the API never answers it. A test fails a route without `raises(...)`, and an operation whose declarations are missing.

`code` is stable: clients branch on it, so a code is never renamed or reused. Each one is a `HorizonError` subclass with its status and title, and a test fails while this table and the code differ:

| Code                             | Status | Title                                       | Defined in                                    |
| -------------------------------- | ------ | ------------------------------------------- | --------------------------------------------- |
| `agent_not_found`                | 404    | Agent not found                             | `modules.ingestion.domain.agents`             |
| `agent_plan_not_found`           | 404    | No job plan                                 | `modules.ingestion.domain.agent_plans`        |
| `agent_plans_unavailable`        | 503    | Job plans unavailable                       | `modules.ingestion.domain.agent_plans`        |
| `agent_refused`                  | 401    | Agent not recognised                        | `modules.ingestion.domain.agents`             |
| `already_ingested`               | 409    | Upload already ingested                     | `modules.ingestion.domain.errors`             |
| `api_key_limit_reached`          | 409    | API key limit reached                       | `modules.identity.domain.keys`                |
| `api_key_not_found`              | 404    | API key not found                           | `modules.identity.domain.keys`                |
| `audit_error`                    | 400    | Audit request rejected                      | `modules.audit.domain.errors`                 |
| `batch_not_found`                | 404    | Batch not found                             | `modules.ingestion.domain.errors`             |
| `billing_error`                  | 400    | Billing request rejected                    | `modules.billing.domain.errors`               |
| `catalog_error`                  | 400    | Catalog request rejected                    | `modules.catalog.domain.errors`               |
| `conform_failed`                 | 422    | File does not fit the dataset               | `modules.ingestion.domain.errors`             |
| `demand_snapshot_not_found`      | 404    | Demand snapshot not found                   | `modules.ingestion.domain.errors`             |
| `demand_type_required`           | 422    | Demand type required                        | `modules.planning.domain.errors`              |
| `dq_report_not_found`            | 404    | Data quality report not found               | `modules.ingestion.domain.errors`             |
| `federated_user`                 | 409    | Federated user                              | `modules.tenancy.domain.errors`               |
| `flag_not_found`                 | 404    | Feature flag not found                      | `modules.tenancy.domain.errors`               |
| `flag_not_tenant_choice`         | 409    | Feature flag is not a tenant choice         | `modules.tenancy.domain.errors`               |
| `entity_exists`                  | 409    | Code already in master data                 | `modules.catalog.domain.errors`               |
| `entity_not_found`               | 404    | Master data entity not found                | `modules.catalog.domain.errors`               |
| `forbidden`                      | 403    | Forbidden                                   | `core.http.errors`                            |
| `forecasting_error`              | 400    | Forecasting request rejected                | `modules.forecasting.domain.errors`           |
| `gateway_overloaded`             | 503    | Gateway busy                                | `horizon_gateway.limits`                      |
| `hierarchy_version_conflict`     | 409    | Hierarchy changed meanwhile                 | `modules.catalog.domain.errors`               |
| `hierarchy_version_not_found`    | 404    | Hierarchy version not found                 | `modules.catalog.domain.errors`               |
| `history_too_short`              | 422    | Not enough history for a forecast run       | `modules.forecasting.domain.errors`           |
| `identity_error`                 | 400    | Identity request rejected                   | `modules.identity.domain.keys`                |
| `identity_provider_unavailable`  | 503    | Identity provider unavailable               | `modules.tenancy.domain.errors`               |
| `identity_unavailable`           | 503    | Identity provider unavailable               | `core.http.errors`                            |
| `idempotency_key_in_use`         | 409    | Idempotency-Key in use                      | `core.http.errors`                            |
| `idempotency_key_reused`         | 422    | Idempotency-Key reused with another request | `core.http.errors`                            |
| `idempotent_response_too_large`  | 500    | Internal error                              | `core.http.errors`                            |
| `ingestion_error`                | 400    | Ingestion request rejected                  | `modules.ingestion.domain.errors`             |
| `internal_error`                 | 500    | Internal error                              | `core.errors`                                 |
| `invitation_not_found`           | 404    | Invitation not found                        | `modules.tenancy.domain.errors`               |
| `invitation_not_possible`        | 409    | Invitation not possible                     | `modules.tenancy.domain.errors`               |
| `invalid_billing_terms`          | 422    | Invalid billing terms                       | `modules.billing.domain.prices`               |
| `invoice_not_found`              | 404    | Invoice not found                           | `modules.billing.domain.invoices`             |
| `invalid_agent`                  | 422    | Invalid agent                               | `modules.ingestion.domain.agents`             |
| `invalid_api_key`                | 422    | Invalid API key                             | `modules.identity.domain.keys`                |
| `invalid_attributes`             | 422    | Invalid attributes                          | `modules.catalog.domain.errors`               |
| `invalid_csr`                    | 422    | Invalid certificate signing request         | `horizon_gateway.authority`                   |
| `invalid_cursor`                 | 400    | Invalid cursor                              | `core.http.errors`                            |
| `invalid_dataset`                | 422    | Invalid dataset                             | `modules.catalog.domain.errors`               |
| `invalid_grain`                  | 422    | Invalid grain                               | `core.canonical.contracts`                    |
| `invalid_header`                 | 422    | Invalid header                              | `modules.ingestion.domain.errors`             |
| `invalid_hierarchy`              | 422    | Invalid hierarchy                           | `modules.catalog.domain.errors`               |
| `invalid_idempotency_key`        | 400    | Invalid Idempotency-Key                     | `core.http.errors`                            |
| `invalid_lake_path`              | 500    | Invalid lake path                           | `core.lake`                                   |
| `invalid_mapping`                | 422    | Invalid mapping                             | `modules.ingestion.domain.errors`             |
| `invalid_parts`                  | 422    | Invalid parts                               | `modules.ingestion.domain.errors`             |
| `invalid_plan`                   | 422    | Invalid plan                                | `modules.billing.domain.usage`                |
| `invalid_run_request`            | 422    | Invalid forecast run request                | `modules.forecasting.domain.errors`           |
| `invalid_slug`                   | 422    | Invalid slug                                | `modules.tenancy.domain.errors`               |
| `invalid_source_mapping`         | 422    | Invalid source mapping                      | `modules.ingestion.domain.source_mappings`    |
| `invalid_tenant_name`            | 422    | Invalid tenant name                         | `modules.tenancy.domain.errors`               |
| `invalid_window`                 | 422    | Invalid window                              | `modules.ingestion.domain.source_mappings`    |
| `job_not_approved`               | 409    | Job not approved                            | `modules.ingestion.domain.source_mappings`    |
| `mapping_not_found`              | 404    | Mapping not found                           | `modules.ingestion.domain.errors`             |
| `model_weights_unavailable`      | 503    | Model weights unavailable                   | `modules.forecasting.domain.errors`           |
| `export_expired`                 | 410    | Export expired                              | `modules.forecasting.domain.exports`          |
| `forecast_schedule_not_found`    | 404    | Forecast schedule not found                 | `modules.forecasting.domain.schedules`        |
| `export_not_found`               | 404    | Export not found                            | `modules.forecasting.domain.exports`          |
| `export_not_ready`               | 409    | Export not ready                            | `modules.forecasting.domain.exports`          |
| `notification_not_found`         | 404    | Notification not found                      | `modules.notifications.domain.errors`         |
| `notifications_error`            | 400    | Notifications request rejected              | `modules.notifications.domain.errors`         |
| `invalid_webhook_url`            | 422    | Invalid webhook URL                         | `modules.webhooks.domain.errors`              |
| `sample_data_refused`            | 409    | Sample data refused                         | `modules.trials.domain.errors`                |
| `sample_load_failed`             | 500    | Sample load failed                          | `modules.trials.domain.errors`                |
| `trials_error`                   | 400    | Trial request rejected                      | `modules.trials.domain.errors`                |
| `webhook_limit_reached`          | 409    | Too many webhooks                           | `modules.webhooks.domain.errors`              |
| `webhook_not_found`              | 404    | Webhook not found                           | `modules.webhooks.domain.errors`              |
| `webhooks_error`                 | 400    | Webhooks request rejected                   | `modules.webhooks.domain.errors`              |
| `webhooks_unavailable`           | 503    | Webhooks unavailable                        | `modules.webhooks.domain.errors`              |
| `roles_shared`                   | 409    | Roles shared with another tenant            | `modules.tenancy.domain.errors`               |
| `scim_busy`                      | 503    | A change of this user is being made         | `modules.tenancy.domain.errors`               |
| `scim_invalid`                   | 400    | SCIM request not valid                      | `modules.tenancy.domain.errors`               |
| `scim_user_exists`               | 409    | User exists                                 | `modules.tenancy.domain.errors`               |
| `scim_user_not_found`            | 404    | No such user                                | `modules.tenancy.domain.errors`               |
| `invalid_sso_settings`           | 422    | Invalid single sign-on settings             | `modules.tenancy.domain.errors`               |
| `roles_from_provider`            | 409    | Roles come from the identity provider       | `modules.tenancy.domain.errors`               |
| `sso_domain_in_use`              | 409    | Domain in use                               | `modules.tenancy.domain.errors`               |
| `sso_domain_limit`               | 409    | No further domain                           | `modules.tenancy.domain.errors`               |
| `sso_domain_not_found`           | 404    | Domain not found                            | `modules.tenancy.domain.errors`               |
| `sso_domain_required`            | 409    | No proven domain                            | `modules.tenancy.domain.errors`               |
| `sso_domain_taken`               | 409    | Domain taken                                | `modules.tenancy.domain.errors`               |
| `sso_needs_local_admin`          | 409    | No tenant admin with a Horizon account      | `modules.tenancy.domain.errors`               |
| `sso_provider_fixed`             | 409    | The provider cannot change                  | `modules.tenancy.domain.errors`               |
| `sso_secret_required`            | 422    | Client secret required                      | `modules.tenancy.domain.errors`               |
| `sso_unavailable`                | 503    | Single sign-on cannot be set up now         | `modules.tenancy.domain.errors`               |
| `support_access_exists`          | 409    | A support access waits or is open           | `modules.tenancy.domain.errors`               |
| `support_access_not_found`       | 404    | Support access not found                    | `modules.tenancy.domain.errors`               |
| `support_access_wrong_state`     | 409    | The support access is in another state      | `modules.tenancy.domain.errors`               |
| `support_item_not_found`         | 404    | Not found in the tenant                     | `horizon_console.support`                     |
| `support_reads_used`             | 409    | No reads left in this support access        | `modules.tenancy.domain.errors`               |
| `schedule_limit_reached`         | 409    | Forecast schedule limit reached             | `modules.forecasting.domain.schedules`        |
| `invalid_schedule`               | 422    | Forecast schedule is not valid              | `modules.forecasting.domain.schedules`        |
| `export_too_large`               | 422    | Export too large for XLSX                   | `modules.forecasting.domain.exports`          |
| `master_data_rejected`           | 409    | Master data rejected                        | `modules.catalog.domain.errors`               |
| `method_not_allowed`             | 405    | Method not allowed                          | `core.http.errors`                            |
| `not_supported`                  | 501    | Not supported                               | `core.http.errors`                            |
| `not_found`                      | 404    | Not found                                   | `core.http.errors`                            |
| `last_tenant_admin`              | 409    | Last tenant admin                           | `modules.tenancy.domain.errors`               |
| `managed_member`                 | 409    | Managed member                              | `modules.tenancy.domain.errors`               |
| `members_sync_refused`           | 409    | Members not compared                        | `modules.tenancy.domain.errors`               |
| `member_change_not_found`        | 404    | Member change not found                     | `modules.tenancy.domain.errors`               |
| `member_changed`                 | 409    | Member changed meanwhile                    | `modules.tenancy.domain.errors`               |
| `member_exists`                  | 409    | Already a member                            | `modules.tenancy.domain.errors`               |
| `member_not_found`               | 404    | Member not found                            | `modules.tenancy.domain.errors`               |
| `organization_conflict`          | 409    | Organization conflict                       | `modules.tenancy.domain.errors`               |
| `own_membership`                 | 409    | Own membership                              | `modules.tenancy.domain.errors`               |
| `adjustment_built_on`            | 409    | Later edits stand on this one               | `modules.planning.domain.errors`              |
| `adjustment_not_found`           | 404    | Edit not found                              | `modules.planning.domain.errors`              |
| `adjustment_stale`               | 409    | The plan changed since                      | `modules.planning.domain.errors`              |
| `adjustments_pending`            | 409    | Edits are still being applied               | `modules.planning.domain.errors`              |
| `grid_load_failed`               | 409    | The grid could not be prepared              | `modules.planning.domain.errors`              |
| `grid_not_ready`                 | 409    | The grid is being prepared                  | `modules.planning.domain.errors`              |
| `invalid_adjustment`             | 422    | Invalid adjustment                          | `modules.planning.domain.errors`              |
| `invalid_grid_query`             | 422    | Invalid grid query                          | `modules.planning.domain.errors`              |
| `copilot_error`                  | 400    | Copilot request rejected                    | `modules.copilot.domain.errors`               |
| `invalid_metric_query`           | 422    | Invalid metric query                        | `modules.copilot.domain.errors`               |
| `metric_query_too_large`         | 422    | Metric query reads too much                 | `modules.copilot.domain.errors`               |
| `locks_exceed_total`             | 409    | The locked cells have more than this total  | `modules.planning.domain.errors`              |
| `nothing_to_spread`              | 422    | Nothing to spread the edit over             | `modules.planning.domain.errors`              |
| `periods_gone`                   | 422    | The plan no longer has these periods        | `modules.planning.domain.errors`              |
| `comment_not_found`              | 404    | Comment not found                           | `modules.planning.domain.errors`              |
| `invalid_comment`                | 422    | Invalid comment                             | `modules.planning.domain.errors`              |
| `too_many_comments`              | 409    | Too many comments                           | `modules.planning.domain.errors`              |
| `unknown_mention`                | 422    | Nobody to mention                           | `modules.planning.domain.errors`              |
| `demand_review_not_found`        | 404    | Demand review not found                     | `modules.planning.domain.errors`              |
| `invalid_demand_review`          | 422    | Invalid demand review                       | `modules.planning.domain.errors`              |
| `unknown_review_owner`           | 422    | Nobody to own the review                    | `modules.planning.domain.errors`              |
| `demand_review_stale`            | 409    | The plan changed since it was read          | `modules.planning.domain.errors`              |
| `demand_review_open`             | 409    | The demand review is not signed off         | `modules.planning.domain.errors`              |
| `invalid_sop_cycle`              | 422    | Invalid S&OP cycle                          | `modules.sop.domain.errors`                   |
| `plan_in_sop_cycle`              | 409    | Plan is in an S&OP cycle                    | `modules.planning.domain.errors`              |
| `sop_cycle_exists`               | 409    | The month has a cycle already               | `modules.sop.domain.errors`                   |
| `sop_cycle_not_found`            | 404    | S&OP cycle not found                        | `modules.sop.domain.errors`                   |
| `sop_cycle_over`                 | 409    | The S&OP cycle is over                      | `modules.sop.domain.errors`                   |
| `sop_error`                      | 400    | S&OP request rejected                       | `modules.sop.domain.errors`                   |
| `sop_plan_changed`               | 409    | The cycle's plan has changed                | `modules.sop.domain.errors`                   |
| `sop_plan_not_ready`             | 409    | The cycle's plan is not in review           | `modules.sop.domain.errors`                   |
| `sop_plan_refused`               | 409    | The cycle cannot take this plan             | `modules.sop.domain.errors`                   |
| `sop_stage_not_current`          | 409    | It is not this stage's turn                 | `modules.sop.domain.errors`                   |
| `sop_stage_not_passed`           | 409    | The stage was not passed                    | `modules.sop.domain.errors`                   |
| `sop_stage_passed`               | 409    | The stage was passed                        | `modules.sop.domain.errors`                   |
| `sop_task_not_found`             | 404    | Task not found                              | `modules.sop.domain.errors`                   |
| `sop_task_wrong_state`           | 409    | The task is in another state                | `modules.sop.domain.errors`                   |
| `sop_tasks_open`                 | 409    | The stage has open tasks                    | `modules.sop.domain.errors`                   |
| `too_many_sop_tasks`             | 409    | The stage has too many tasks                | `modules.sop.domain.errors`                   |
| `unknown_sop_member`             | 422    | Unknown member                              | `modules.sop.domain.errors`                   |
| `scope_locked`                   | 409    | The scope is locked                         | `modules.planning.domain.errors`              |
| `too_many_locks`                 | 409    | Too many locks                              | `modules.planning.domain.errors`              |
| `plan_version_not_found`         | 404    | Plan version not found                      | `modules.planning.domain.errors`              |
| `plan_version_wrong_state`       | 409    | Plan version is in another state            | `modules.planning.domain.errors`              |
| `planning_error`                 | 400    | Planning request rejected                   | `modules.planning.domain.errors`              |
| `precondition_failed`            | 412    | Resource changed meanwhile                  | `core.http.errors`                            |
| `precondition_required`          | 428    | If-Match required                           | `core.http.errors`                            |
| `projection_mismatch`            | 409    | Projection does not match the lake          | `core.clickhouse_loads`                       |
| `projection_pruned`              | 409    | Forecast run projections were pruned        | `modules.forecasting.application.projections` |
| `quota_exceeded`                 | 429    | Ingestion quota exceeded                    | `modules.ingestion.domain.agents`             |
| `rate_limited`                   | 429    | Too many requests                           | `core.http.errors`                            |
| `request_rejected`               | 400    | Request rejected                            | `core.http.errors`                            |
| `request_too_large`              | 413    | Request body too large                      | `core.http.errors`                            |
| `run_inputs_changed`             | 409    | Forecast run inputs changed                 | `modules.forecasting.domain.errors`           |
| `run_not_completed`              | 409    | Forecast run is not completed               | `modules.forecasting.domain.runs`             |
| `run_not_found`                  | 404    | Forecast run not found                      | `modules.forecasting.domain.runs`             |
| `run_not_projected`              | 409    | Forecast run is not projected               | `modules.forecasting.domain.review`           |
| `run_not_published`              | 409    | Forecast run is not the published one       | `modules.forecasting.domain.errors`           |
| `run_of_another_scope`           | 422    | The forecast run is of another scope        | `modules.planning.domain.errors`              |
| `run_not_running`                | 409    | Forecast run is not running                 | `modules.forecasting.domain.runs`             |
| `run_without_inventory_policies` | 409    | Forecast run has no inventory policies      | `modules.forecasting.domain.run_policies`     |
| `run_without_ranges`             | 409    | Forecast run has no ranges for groups       | `modules.forecasting.domain.ranges`           |
| `run_outputs_invalid`            | 409    | Forecast run outputs failed verification    | `modules.forecasting.domain.runs`             |
| `run_projections_not_ready`      | 409    | Forecast run projections are not ready      | `modules.forecasting.application.runs`        |
| `series_not_found`               | 404    | Series not found in this run                | `modules.forecasting.domain.review`           |
| `serving_busy`                   | 503    | Serving store busy                          | `core.http.errors`                            |
| `serving_unavailable`            | 503    | Serving store unavailable                   | `core.http.errors`                            |
| `snapshot_not_projected`         | 409    | Demand snapshot not loaded                  | `modules.ingestion.domain.errors`             |
| `source_mapping_conflict`        | 409    | Dataset already fed by another mapping      | `modules.ingestion.domain.source_mappings`    |
| `source_mapping_limit_reached`   | 409    | Source mapping limit reached                | `modules.ingestion.domain.source_mappings`    |
| `source_mapping_not_found`       | 404    | Source mapping not found                    | `modules.ingestion.domain.source_mappings`    |
| `tenancy_error`                  | 400    | Tenancy request rejected                    | `modules.tenancy.domain.errors`               |
| `tenant_context_missing`         | 500    | Tenant context missing                      | `core.unit_of_work`                           |
| `tenant_grant_rejected`          | 403    | Tenant grant rejected                       | `core.grants`                                 |
| `tenant_not_found`               | 404    | Tenant not found                            | `modules.tenancy.domain.errors`               |
| `closing_changed`                | 409    | Closing changed meanwhile                   | `modules.tenancy.domain.errors`               |
| `erasure_refused`                | 409    | Erasure refused                             | `modules.tenancy.domain.errors`               |
| `tenant_erased`                  | 409    | Tenant erased                               | `modules.tenancy.domain.errors`               |
| `invalid_reference`              | 422    | Invalid reference                           | `modules.tenancy.domain.errors`               |
| `tenant_not_active`              | 409    | Tenant not active                           | `modules.tenancy.domain.errors`               |
| `tenant_not_closed`              | 409    | Tenant not closed                           | `modules.tenancy.domain.errors`               |
| `tenant_slug_mismatch`           | 409    | Tenant and slug do not match                | `modules.tenancy.domain.errors`               |
| `account_email_mismatch`         | 409    | User and e-mail do not match                | `modules.tenancy.domain.errors`               |
| `address_taken`                  | 409    | Address taken                               | `modules.tenancy.domain.errors`               |
| `invalid_correction`             | 422    | Invalid correction                          | `modules.tenancy.domain.errors`               |
| `tenant_request_not_found`       | 404    | Request not found                           | `modules.tenancy.domain.errors`               |
| `tenant_request_open`            | 409    | Slug already asked for                      | `modules.tenancy.domain.errors`               |
| `tenant_requests_full`           | 409    | Too many requests waiting                   | `modules.tenancy.domain.errors`               |
| `tenant_slug_taken`              | 409    | Slug already taken                          | `modules.tenancy.domain.errors`               |
| `too_many_rows`                  | 422    | Too many rows                               | `modules.ingestion.infrastructure.parsing`    |
| `unauthenticated`                | 401    | Authentication required                     | `core.http.errors`                            |
| `unreadable_file`                | 422    | Unreadable file                             | `modules.ingestion.infrastructure.parsing`    |
| `unsupported_file`               | 422    | Unsupported file                            | `modules.ingestion.domain.errors`             |
| `upload_expired`                 | 409    | Upload expired                              | `modules.ingestion.domain.errors`             |
| `upload_not_found`               | 404    | Upload not found                            | `modules.ingestion.domain.errors`             |
| `upload_not_ready`               | 409    | Upload not ready                            | `modules.ingestion.domain.errors`             |
| `user_not_found`                 | 404    | User not found                              | `modules.tenancy.domain.errors`               |
| `validation_failed`              | 422    | Request validation failed                   | `core.http.errors`                            |
| `workflows_unavailable`          | 503    | Background work unavailable                 | `core.http.errors`                            |
| `event_not_found`                | 404    | Event not found                             | `modules.forecasting.domain.errors`           |
| `invalid_event`                  | 422    | Invalid event                               | `modules.forecasting.domain.errors`           |
| `inventory_error`                | 400    | Inventory request rejected                  | `modules.inventory.domain.errors`             |
| `invalid_inventory_policy`       | 422    | Invalid inventory policy                    | `modules.inventory.domain.errors`             |
| `invalid_segmentation_settings`  | 422    | Invalid segmentation settings               | `modules.inventory.domain.errors`             |
| `inventory_balances_missing`     | 409    | No inventory balances to compare with       | `modules.forecasting.domain.inventory_health` |
| `inventory_snapshot_not_found`   | 404    | Inventory snapshot not found                | `modules.ingestion.domain.errors`             |
| `too_many_events`                | 409    | Too many events                             | `modules.forecasting.domain.errors`           |
| `unknown_grouping`               | 422    | Forecast run cannot be grouped by this key  | `modules.forecasting.domain.ranges`           |
| `unknown_item_locations`         | 422    | Unknown items or locations                  | `modules.inventory.domain.errors`             |
| `calculation_not_found`          | 404    | Calculation not found                       | `modules.inventory.domain.errors`             |
| `calculation_running`            | 409    | Calculation running                         | `modules.inventory.domain.errors`             |
| `inventory_balances_old`         | 409    | Old inventory balances                      | `modules.inventory.domain.errors`             |
| `invalid_order_quantity`         | 422    | Invalid order quantity                      | `modules.inventory.domain.errors`             |
| `invalid_simulation`             | 422    | Invalid policy simulation                   | `modules.inventory.domain.errors`             |
| `nothing_to_release`             | 409    | Nothing to release                          | `modules.inventory.domain.errors`             |
| `plan_without_locations`         | 409    | Plan without locations                      | `modules.inventory.domain.errors`             |
| `recommendation_changed`         | 409    | Recommendation changed                      | `modules.inventory.domain.errors`             |
| `recommendation_not_found`       | 404    | Recommendation not found                    | `modules.inventory.domain.errors`             |
| `release_not_found`              | 404    | Purchase release not found                  | `modules.inventory.domain.errors`             |
| `simulation_not_found`           | 404    | Policy simulation not found                 | `modules.inventory.domain.errors`             |
| `simulation_running`             | 409    | Policy simulation running                   | `modules.inventory.domain.errors`             |
| `simulation_too_large`           | 422    | Policy simulation too large                 | `modules.inventory.domain.errors`             |
| `unknown_locations`              | 422    | Unknown locations                           | `modules.forecasting.domain.errors`           |

### 3.4 Idempotency

All `POST` endpoints that create resources or trigger jobs accept `Idempotency-Key` (1 to 255 visible ASCII characters). Keys are stored for 24 h per tenant; a retry with the same key and request returns the original response (status, body, `Location`) with `Idempotent-Replayed: true`; the same key with another method, path, query, content type, body or user returns `422 idempotency_key_reused`. Without the header a `POST` runs each time.

Keys live in PostgreSQL (`platform.idempotency_keys`, a tenant table), written in the same transaction as what the request creates (`horizon.core.http.idempotency`). The create and its key commit together or not at all, so a failed create can be retried with the same key. That covers database writes; a create that starts a job uses the key's `workflow_key` as the workflow's key, so a create that runs again finds the job already started. A concurrent duplicate waits up to 2 s for the first transaction (`respond` is the first statement of the create's transaction), then replays its response; a create still running answers `409 idempotency_key_in_use`, so retries of a slow create hold no connections. Answers below 500 are stored and replayed (a `409` replays as a `409`); a `5xx` the create answers itself is not kept, and the retry runs again. The cache is not used: it evicts under memory pressure, and a lost key would turn a retry into a duplicate. A stored response is at most 64 KiB, since a create answers with ids and links; a larger one is a fault of the endpoint (`500`). Expired keys are taken over by the next request with that key.

A daily purge removes them per tenant (`horizon.core.workflows.idempotency_purge`), so the table holds at most about two days of keyed `POST`s (keys expire after a day, and the purge runs once a day):

- **Scheduling:** a tenant's first key writes its row in `core.due_work` in the same transaction, due a day later. The scheduler ([ADR-0020](../02-adr/0020-scheduled-tenant-starts.md)) then takes the row once a day. With no expired key it starts nothing; otherwise it starts one workflow with a grant for that workflow alone.
- **Deletes:** the worker deletes as `worker_rt`, which may only read and delete keys, in the tenant's context. It deletes 1,000 keys per transaction, oldest first through `(tenant_id, created_at)`, and at most 2 million keys a day per tenant.
- **Keys taken over:** a key that a request is taking over is waited for (at most 5 s) and checked again, so it stays.
- **Limits:** a purge stops after 30 min, its grant's TTL, and the rest waits a day. Measured on the local stack: 200,000 keys in about 2 s, and the purge row adds about 0.2 ms to a keyed `POST`. Keys written before the purge existed are purged from the first day after the tenant's next keyed `POST`.

Every `POST` declares `idempotency` or `not_idempotent(reason)`, and a test fails a route that declares neither. The contract shows `Idempotency-Key` as an optional header of every `POST` that takes it.

### 3.5 Concurrency control

Mutable resources expose `ETag`; updates require `If-Match`. Plan adjustments name the `base_seq` they were made on instead (§4).

A route that changes a resource takes `IfMatch` (`horizon.core.http.preconditions`) and checks it under a lock on the resource, in the transaction of the change: without the header the answer is `428 precondition_required`, and `412 precondition_failed` when the resource is another version by now. A new hierarchy version names the version it was made from in its body (`base_version`), since versions never change; `409 hierarchy_version_conflict` when there is a newer one.

### 3.6 Long-running operations

Anything that may take more than ~2 s returns `202 Accepted` with a **job**:

```json
{
  "job_id": "job_01JF…",
  "status": "running",
  "progress": 0.35,
  "links": { "self": "/v1/jobs/job_01JF…" }
}
```

Clients poll `/jobs/{id}` or, better, subscribe to WebSocket / webhook events. Jobs map one to one onto Temporal workflows.

### 3.7 Rate limits

Token buckets in Valkey, per user or API key and per tenant (`horizon.core.http.rate_limits`), under the cache's tenant prefix (`t:{<tenant>}:rl:…`, §4.2 of 08). Headers: `RateLimit-Limit`, `RateLimit-Remaining`, `RateLimit-Reset` (IETF draft), for the bucket that refused the request, or else the one with the smallest share left. Over the limit: `429 rate_limited` with `Retry-After`. Defaults: 600 requests / minute per user, 1,200 per API key and 6,000 per tenant, its users and keys together (`HORIZON_RATE_LIMIT_USER_PER_MINUTE`, `HORIZON_RATE_LIMIT_KEY_PER_MINUTE`, `HORIZON_RATE_LIMIT_TENANT_PER_MINUTE`), so one tenant cannot take the whole API. Expensive endpoints cost more tokens per request (`grid:query` 5, so 120 / minute; exports 60, so 10 / minute); a cost above a bucket's size is a fault of the route (`500`), since the request could never run.

One Lua script checks and spends both buckets atomically with the server's clock; the keys share a hash tag per tenant, so it holds on a cluster. Checks go to Valkey in pipelines of at most 100, one after the other on one connection (`horizon.core.valkey`, shared with the cache), so a burst does not cost a connection per request. When Valkey does not answer a pipeline within 100 ms, its requests pass (fail open): the limits protect capacity, not isolation, and a cache outage must not stop the API. The 100 ms are Valkey's time: the wait in the queue and the time the API itself is busy (event-loop lag) do not count, so load does not turn the limits off. A check waits for its turn at most 0.75 s of Valkey's time, then passes; a pipeline that fails halves the size of the next ones, which grow back as they succeed. With every core busy, 2,000 concurrent checks all get an answer, where one pipeline for the whole burst let all 2,000 pass (measured on the local stack). After three failed pipelines in a row, checks are skipped for 1 second, then one pipeline probes Valkey. The API opens the connection and loads the scripts before it serves. The scripts run by `EVALSHA`: one round trip, and a Valkey that forgot the script after a restart gets it once more. The span records it, and a warning is logged at most every 10 seconds. Every `/v1` route is built with `api_router`, which applies the caller's identity and the limits.

## 4. Bulk data endpoints

The ingestion API is built for volume: file bytes never pass through the API. File uploads (CSV, XLSX, Parquet; [data platform §2.3](02-data-platform.md#23-file-upload)) work like this:

1. `POST /v1/uploads` with the file's name, content type and exact size → `201` with the upload id, a **pre-signed, write-once PUT URL** for that size and type, the headers to send and the expiry (15 minutes). It accepts `Idempotency-Key`; a replay returns the same URL, so after the expiry ask for a new upload.
2. The client sends the file to the URL with one `PUT` (no API bottleneck).
3. `POST /v1/uploads/{id}:complete` → `202`; a workflow inspects the file (size, type from its bytes, checksum, header). `GET /v1/uploads/{id}` returns the status, the rejection code, the header and, once it is ingested, its batch. `GET /v1/uploads` lists the uploads the same way, newest first.
4. `GET /v1/datasets` lists the datasets a file can be mapped to, with their columns, the values a column allows and the keys and buckets of a grain. `GET` / `PUT /v1/uploads/{id}/mappings/{dataset}` read and save the tenant's column mapping for the file's columns. For demand history and inventory the mapping declares the grain (`keys` and `bucket`); without it the answer is `422 invalid_grain`.
5. `POST /v1/uploads/{id}:ingest` with the dataset → `202` with the batch; one batch per upload, so asking again returns it. `GET /v1/batches/{id}` returns the status, the row count and the problems (counts and row numbers, never values). Poll it until the status is `committed`, `quarantined` or `failed`; `staging` and `staged` are still in progress. A batch that passes its checks goes through `validated` on its way to `committed`. For demand history and inventory, `snapshot_id` then names its [snapshot](02-data-platform.md#24-demand-snapshots); items, locations, customers, channels, item-locations and hierarchies are loaded into the [catalog](02-data-platform.md#25-inventory-and-master-data) and have none. Levels, nodes and leaves load together: until each has a validated batch, a hierarchy batch stays `validated` and `waiting_for` names the missing datasets, so stop polling there too. A hierarchy set whose tree is invalid also stays `validated`. A batch with a row the catalog refuses (`attributes` that are not a JSON object) ends `failed`, and its problems say how many rows and which.
6. `GET /v1/batches/{id}/dq-report` returns the data quality findings and totals ([data platform §2.2](02-data-platform.md#22-data-quality-rules)), and `…/dq-report/series` pages through the counts per series. Both are `404 dq_report_not_found` until the batch is checked.
7. `GET` / `PUT /v1/dq-settings` say whether codes missing from master data warn or block; only `tenant-admin` may change it. `GET /v1/data-readiness` returns the readiness score and its parts ([data platform §2.6](02-data-platform.md#26-data-readiness-score)).
8. `GET /v1/demand-snapshots/{id}/rows` pages through a demand snapshot's rows, from ClickHouse: the newest month first, by series and period within a file (a month above 1,000,000 rows has several), with an optional `search` in the codes. The id is the batch's `snapshot_id`, or the one that `GET /v1/data-readiness` gives per grain. The rows are there shortly after the commit. Until then, and once the snapshot was replaced and its rows deleted ([data platform §4.4](02-data-platform.md#44-forecast-retention-per-run)), the answer is `409 snapshot_not_projected`.
9. `GET /v1/inventory-snapshots` pages through the inventory snapshots of every grain, the newest first: id, grain, version, `created_at`, and the days of the first and last balance (null when it has none). A forecast run may be given one.

Request bodies are at most 1 MiB (`413 request_too_large`), checked before the body is read: files never come this way. Writing needs `tenant-admin` or `planning-admin`; reading needs any role of the tenant (08 §3). Without Temporal, the routes that start a workflow answer `503 workflows_unavailable`.

A forecast run starts with `POST /v1/forecast-runs` (`tenant-admin` or `planning-admin`, `Idempotency-Key`): the snapshot, optionally an inventory snapshot whose balances find stockouts ([forecasting §4.2](04-forecasting-engine.md#42-stockouts-found-from-inventory)), the scope, the as-of date, the horizon, the history window and the backtest's horizon, step, decision lag and origins, and optionally `pins`, the models chosen by hand ([forecasting §7](04-forecasting-engine.md#7-model-selection-and-ensembling); without the field the run has those of the scope's published run). It answers `202` with the run's id and `Location`. The worker turns the request into the run's manifest (the models, choice rule and method versions of its code) and registers the run, so `GET /v1/forecast-runs/{id}` answers `404` for the first seconds, then the run as `running`. A snapshot the tenant does not have is `404 demand_snapshot_not_found`, or `404 inventory_snapshot_not_found` for the inventory one, and settings that cannot make a run are `422`: the API checks everything the worker checks when it registers the run, so an accepted request becomes a run. The workflow starts before the request's transaction commits, so a start whose answer was lost may have started a run: a client that retries sends the same `Idempotency-Key`, and the same key with the same settings names the same run, even after the key has expired.

Master data is also managed one entity at a time ([data platform §2.5](02-data-platform.md#25-inventory-and-master-data)). `/v1/items`, `/v1/locations`, `/v1/customers` and `/v1/channels` have the same operations:

1. `POST` adds an entity and answers its id. A code the tenant has, inactive and placeholder ones included, is `409 entity_exists`.
2. `GET` lists them by code, filtered by `code` and `active`, and `GET …/{id}` reads one, with its `ETag`. Both take `as_of`, a time, and then answer with the values that were valid at it.
3. `PUT …/{id}` with `If-Match` replaces every value but the code, and makes the entity active. Values that change nothing add no version.
4. `DELETE …/{id}` makes the entity inactive. Nothing is deleted.
5. `GET …/{id}/versions` lists every version, the newest first, with `valid_from`, `valid_to` and the `batch_id` of the load that made it (null for a change through the API).

A unit cost or price is `{ "amount": "12.50" }`, in the tenant's currency. `currency` (§1) joins it when tenants have one.

`GET /v1/hierarchies` lists the latest version of each of `product`, `location`, `customer` and `channel`, and `…/{hierarchy}/versions/{v}`, `/nodes` and `/leaves` read any version. `POST /v1/hierarchies/{hierarchy}/versions` takes a whole tree (levels, nodes and leaves) and makes it the next version (`201`); a tree equal to the latest version adds none (`200`). A tree is refused (`422 invalid_hierarchy`) when a node is not one level below its parent, which a cycle also breaks, when a leaf is not under a level-2 node, or when a leaf names a code the tenant does not have. A tree larger than a request body (1 MiB) comes by file.

Entities need `data.ingest`, as their files do; a new hierarchy version needs `hierarchies.configure`; any role reads.

Members are managed by tenant admins (`users.manage`), and every change is made in the background by the identity worker ([security §2](08-multi-tenancy-and-security.md#2-identity)):

1. `POST /v1/invitations` with an e-mail, the roles and the mail's language (`pt-BR` or `en`). The same address again sends a new link. A member's address is `409 member_exists`.
2. The invitee opens the link, sets a password, signs in and calls `POST /v1/invitations:accept`. It needs no permission and takes no id: the invitation is the token's own. The roles come with the next access token.
3. `GET /v1/members` lists members and people invited; `GET /v1/members/{id}` reads one, with its `ETag`. `through_provider` says who signs in through the organization's own provider, and `roles_from_provider` that its groups decide their roles.
4. `PUT /v1/members/{id}/roles` with `If-Match` replaces the roles and ends the member's sessions. `DELETE /v1/members/{id}` removes a member, or cancels an invitation. On oneself both are `409 own_membership`. A change that would leave the tenant without a tenant admin ends as `failed` with `last_tenant_admin`.

Each answers `202` with a change and its `Location`. `GET /v1/member-changes/{id}` says `running`, `done` or `failed`, with an `error_code`: one of the table in §3.3, `change_not_made` when the identity provider could not be reached or refused the worker, or `change_lost` when the job was lost. A failed change can be asked for again.

A tenant's sign-in through its own identity provider is set up with `sso.manage` ([security §2.1](08-multi-tenancy-and-security.md#21-sign-in-through-a-tenants-own-provider)), and made by the same worker. `GET /v1/sso` answers the domains, the connection, what to register at the provider and, as `ETag`, the connection's version. `POST /v1/sso/domains` adds a domain and answers the DNS record that proves it; `POST /v1/sso/domains/{id}:verify` looks it up; `DELETE /v1/sso/domains/{id}` removes it. `PUT /v1/sso/connection` with `If-Match` makes the connection exactly what it says, on or off. The last three answer `202`: `GET /v1/sso` says how each ended. A client secret goes in and never comes out.

Support access is answered with `support_access.manage`, which only tenant admins have ([security §2.3](08-multi-tenancy-and-security.md#23-support-access)). `GET /v1/support-accesses` lists what the Horizon team asked for, the newest first, with its `state`: `waiting`, `open`, `declined`, `withdrawn`, `unanswered` or `ended`. `POST …/{id}:approve` and `:decline` answer one that waits, and `:end` ends an open one at once. Each works once; after that, or when somebody else was faster, it is `409 support_access_wrong_state`. The reads are the events `support_access.read` of `GET /v1/audit-events?target_id={id}`.

A forecast run that `failed` has an `error_code` too: `history_too_short`, `run_inputs_changed`, `run_outputs_invalid` or `model_weights_unavailable` of the table in §3.3, `run_timed_out`, `run_lost` when it stopped and nobody marked its end, or `run_failed` for anything else ([forecasting engine §12.1](04-forecasting-engine.md)). It is null for a run that failed before reasons were kept.

Exports leave the same way, without passing through the API ([data platform §7](02-data-platform.md#7-data-exports-and-sharing)). Forecast run exports work like this:

1. `POST /v1/forecast-runs/{run_id}/exports` with `kind` (`forecast` or `holdout`) and `format` (`csv`, `xlsx` or `parquet`) → `202` with the export and its `Location`. Only a completed run is exported (`409 run_not_completed`). Asking again for the same run, kind and format returns the export already made or being made, unless it expires within a day, or has been queued for over 3 hours (its job was lost). A failed export is made again, except an XLSX too large for a worksheet: asking again is `422 export_too_large`, and no job starts.
2. `GET /v1/exports/{id}` returns the status: `queued`, then `ready` with the row count, size and SHA-256, or `failed` with `error_code`: `export_too_large` when an XLSX would not fit in one worksheet (1,048,575 rows under the header; CSV and Parquet have no limit), or `export_failed` for any other failure.
3. `GET /v1/exports/{id}/download` → `307` to a pre-signed GET that lasts 60 seconds, with `Cache-Control: no-store`. It is `409 export_not_ready` until the export is ready, and `410 export_expired` 7 days after it was requested, when the lake deletes the file. Each download is audited (`export.downloaded`), as are the request, the completion and the failure.

A `forecast` export has one row per series and period: the history the run used (the recorded quantity, its state, and the quantity after the run's cleansing), then the forecast (the point and its quantiles), with the series' chosen models (`ets+lgbm+tsb`) and classes. A `holdout` export has one row per segment and lag range of the holdout window: WAPE, bias and MASE of the chosen models next to seasonal naive's. Cells are data, never formulas: XLSX text cells are strings, and a CSV text cell that starts with `=`, `+`, `-`, `@`, a tab or a carriage return gets a leading `'`. A Parquet file keeps each column's type (text, date, number, boolean) and each value as written, with nulls for empty cells: its readers are BI tools and data lakes, which never evaluate a cell. Any role of the tenant may export, as any role reads forecasts.

`POST /v1/plan-versions/{id}/exports` with `format` exports a plan version (#314), in any state, and any role may. The export's `kind` is `plan`, and it has the `plan_version_id` and `edits_seq`, the last of the plan's edits that the file has. The rest is as above: status, download, expiry, audit and the limit of a worksheet. It may also fail with `projection_mismatch`, when ClickHouse does not hold every series of the plan. The file has one row per series and period: the item, location, customer and channel codes, the demand type, `period_start`, `statistical` (the run's forecast) and `consensus` (the plan's number, with its edits). Nothing is added up, so a plan with several demand types has the rows of each. While edits are being applied, the request is `409 adjustments_pending`; before the plan is loaded for the grid, `409 grid_not_ready`, and the load starts. Asking again returns the same export for the same edits and format; after an edit, a new one.

Purchase suggestions (#46, [inventory §6](06-inventory-optimization.md#6-replenishment-suggestions-p2)) need `recommendations.manage`, which supply planners have; any role reads them:

1. `POST /v1/replenishment-calculations` with a `plan_version_id` → `202` with the calculation and its `Location`. The plan is published or frozen (`409 plan_version_wrong_state`). One runs at a time per tenant (`409 calculation_running`). `GET …/{id}` says `running`, `completed`, with how many purchases it proposes and why the others need none, or `failed` with an `error_code`.
2. `GET /v1/recommendations?state=proposed` lists the suggestions of the newest calculation, the most urgent first, narrowed by `item_code` and `location_code`. The other states are `accepted`, `rejected`, `exported` and `expired`.
3. `PUT /v1/recommendations/{id}/quantity` changes a proposal; the new quantity keeps the MOQ and the lots (`422 invalid_order_quantity`). `POST /v1/recommendations:accept`, `:reject` (with a `reason`) and `:reopen` take up to 500 suggestions, each with the `revision` the caller saw: all change, or none (`409 recommendation_changed`, whose problem adds as `recommendations` those that changed since, as they are now; the quantity and a release that names suggestions answer the same way).
4. `POST /v1/purchase-releases` hands the accepted suggestions over, or those it names, up to 50,000, and says how many are `left` (`409 nothing_to_release` when there are none). Send an `Idempotency-Key`. A suggestion is in one release only.
5. An ERP reads `GET /v1/purchase-releases/{id}/lines`, by cursor, also with an API key that has `data.read`. Or `POST /v1/purchase-releases/{id}/exports` with a `format` makes a file, as the exports above; its `kind` is `release`, it has the `release_id`, and its `run_id` is null. Each line has `suggestion_id`, item, location, quantity, order date and expected receipt.
6. A calculation also starts by itself after a publication and after newer stock balances (#553). `GET` and `PUT /v1/inventory/replenishment-settings` read and change that with `automatic`, true until the tenant turns it off.

Policy simulations (#128, [inventory §7](06-inventory-optimization.md#7-policy-simulation)) need `inventory_policies.manage`; any role reads them. They change no policy:

1. `POST /v1/policy-simulations` with a completed `run_id` and one to three `policies` → `202` with the simulation and its `Location`. A policy has a `name` and what it changes in the run's own: `service_levels` by segment, `lead_time_days`, `lead_time_deviation_days`, `review_days`. A `scope` (`segments`, `location_code`, `item_code`) narrows the item-locations. One runs at a time per tenant (`409 simulation_running`).
2. `GET …/{id}` says `running`, `completed` or `failed` with an `error_code`; `simulation_too_large` asks for a narrower scope. A completed one has the policies side by side in `results`, `current` first, in all and by segment, each with its difference to `current`, and in `skipped` why item-locations were left out. The numbers compare policies; they do not promise a service level.
3. `GET /v1/policy-simulations` lists them by cursor, the newest first, without `results` and `skipped` (#564).

The forecast review reads a run without a file ([forecasting §12.1](04-forecasting-engine.md#121-run-identity-and-publication-contract)). Any role reads it:

1. `GET /v1/forecast-runs`, paginated and newest first, filtered by `scope` and `status`.
2. `GET /v1/forecast-runs/{run_id}` returns the manifest, `compared_run_id` and `pins`, `published_at` (when it first became its scope's published run), `accuracy` at the decision lag, and `projected`.
3. `GET /v1/forecast-runs/{run_id}/series` lists the run's series by id, paginated, with `search` on the codes.
4. `GET /v1/forecast-runs/{run_id}/series/{series_id}` returns one chart: the history, the forecast with its quantiles, and seasonal naive. A series id is a 64-bit number, so it travels as a string.
5. `GET /v1/forecast-runs/{run_id}/ranges?by=total|item|location|customer|channel` returns, for each group of series that share a key, the sum of their forecasts and its range by period, paginated by code ([forecasting §9](04-forecasting-engine.md#9-uncertainty-and-calibration)). A group is of one demand type. Ranges cannot be added: ask for the group. `422 unknown_grouping` for a key the series do not have; `409 run_without_ranges` for a run made before #401 or with the choice rule before #28.
6. `GET /v1/forecast-runs/{run_id}/inventory-policies` lists the safety stock, reorder point and order-up-to level of each item-location, paginated by item and location, or of one item with `item_code` (exact). Each has the numbers it came from, and a `*_basis` that says where a value was set ([inventory §4](06-inventory-optimization.md)). Clients must accept a basis they do not know: more may be added. `uncomputed` says why there are no levels. `409 run_without_inventory_policies` for a run made before #33, or loaded before #455 and not re-driven since, or whose projections retention deleted.
7. `GET /v1/forecast-runs/{run_id}/inventory-health` (`by=segment`, the default, or `location`) compares those levels with the newest stock balances: how many item-locations are in each state and their median coverage in days, in total and by group, those with the most out of stock or at risk first ([inventory §9](06-inventory-optimization.md#9-outputs-and-ui) says how a state is worked out). `segment` and `location_code` narrow it. `balances` says which ones were used, their day, and whether they are `old`.
8. `GET /v1/forecast-runs/{run_id}/inventory-health/item-locations` lists the item-locations with their stock, levels and coverage, the worst first, narrowed by `state`, `segment`, `location_code` and `item_code` (exact). The cursor of either read names the balances, so newer ones do not mix into later pages; `400 invalid_cursor` once newer ones replaced them and the weekly retention pass deleted them. Both answer `409 inventory_balances_missing` while no balances are loaded, `409 run_without_inventory_policies` as read 6, and `422 unknown_grouping` for locations of a run that has none.

Reads 3 to 8 answer `409 run_not_projected` until the run's projection is loaded, `503 serving_unavailable` without ClickHouse, and `503 serving_busy` when ClickHouse did not answer this time (busy, the tenant's concurrent-query cap, a timeout, or for reads 7 and 8 no memory left), with `Retry-After`, so the read may be tried again.

The planning grid reads a plan version by levels ([data platform §4.3](02-data-platform.md#43-grid-query-pattern)). Any role reads it, at 5 rate-limit tokens per call. `POST /v1/plan-versions/{plan_version_id}/grid:query` takes:

- `rows`: the levels of the rows, each inside the one before, from any of the four hierarchies: level 1 is the items, locations, customers or channels, and level 8 at most the top. The levels of one hierarchy go down.
- `parents`: the codes of the open rows, for the first levels of `rows`. The answer has the rows of the next level inside them, by code, at most 200 a page. `null` stands for the series under no node, which have a row of their own.
- `filters`: nodes of any level of any hierarchy. A series passes all of them.
- `bucket` (`day`, `week`, `month`, `quarter`), `first` and `last`: the columns, at most 104. Without `bucket` they are the forecast's own periods.
- `demand_type` (`order`, `shipment`, `invoice`, `pos`): which demand the numbers are of. Needed when the run's series have several (`demand_types` of the plan version): two types are never added, so without it the answer is `422 demand_type_required`, which names them. A type the run does not have is `422 invalid_grid_query`. The answer says the type of its numbers.

It answers `409 grid_not_ready`, with `Retry-After`, while the version is loaded for its first query, `409 grid_load_failed` for 15 minutes after a load that failed for good, and `422 invalid_grid_query` for a level the version does not have, or for filters with too many codes (about 30,000 characters in all). Rows hold points only: a sum of quantiles is not a quantile.

`POST /v1/plan-versions/{plan_version_id}/grid:ranges` (#418) takes the same request, its cursor included, and answers the 80 % range of the same rows in the same order, so a client shows the numbers first and asks for the ranges after them. Same permission, cost and errors. The range of a row comes from the joint errors of its series ([forecasting §9](04-forecasting-engine.md#9-uncertainty-and-calibration)):

- `rows`: `low` and `high` by period, at the quantiles in `levels`; `null` for a row of several series with too few errors, such as new items. A row of one series has the series' own calibrated range, also when `measured_series` is 0. `measured_series` beside `series` says how many of the row's series the backtest measured: the others add to the forecast and not to the range.
- `measured_periods`: how many of `periods`, from the first, are as near as those the run's backtest tested. Later ones have a range of the same width, which is probably too narrow.
- `unavailable`: `weeks_only` for months, quarters and days, and for any plan on a run that is not weekly; `run_without_errors` for a plan on a run made before #401 or with the choice rule before #28. Neither is an error: `rows` is empty, and the numbers of `grid:query` stand.

Metric queries ([AI copilot §2.2](07-ai-copilot.md#22-semantic-layer-the-key-safety-and-quality-control), #135) answer the governed metrics by their dimensions, for dashboards and the copilot. `POST /v1/metrics:query` needs `data.read`, and the permission that each metric names (`403 forbidden`). It costs 5 rate-limit tokens:

- `version`: of the semantic model, which says what the names mean. Retiring a version is a breaking change (§6).
- `metrics` (1 to 5, of one source), `dimensions` (up to 4) and `filters` (`dimension` and `codes`; the numbers pass all of them).
- `first`, `last` and `bucket`: the periods, as in the grid. Demand needs both days, at most five years apart. Stock has no periods.
- `run_id`: the run whose forecast and demand are read; without it, the published run of the `default` scope. Stock is of the newest balances, and a plan has a run of its own.
- `plan_version_id`: the plan version that plan metrics are read of, in any state; without it, the one of the `default` scope that was published last. Only they have the levels of the hierarchies as dimensions, such as `location_level_3`.
- `order_by`, a metric, the largest first, and `limit` (100, at most 1,000). There is no cursor: `truncated` says that rows were left out.

The answer names the `run_id`, the `snapshot_id` and the day of the balances that it was read from, and the unit of each metric. For a plan it also has the `plan_version_id`, `edits_seq` and `edits_pending`, as `seq` and `pending` in the grid, and a dimension is `null` for the series under no node of its level, or that have no such member: as in the grid, a plan whose data has no customer has one row by customer, and none for a filter on one. A name or a combination that the version or the data does not have is `422 invalid_metric_query`, and so are demand types that would add up. A query that would read too much is `422 metric_query_too_large`. The rest is as for the reads of a run: `404 run_not_found`, `409 run_not_projected`, `409 inventory_balances_missing`, `503 serving_busy`; and for a plan, as in the grid: `404 plan_version_not_found`, `409 grid_not_ready`, `409 grid_load_failed`.

The edits of a plan version ([planning engine §3](05-planning-engine.md#3-event-sourced-adjustments), #431, #31) need `consensus.edit` and a draft; any role lists them:

1. `POST /v1/plan-versions/{plan_version_id}/adjustments:preview` says what an edit would do, and changes nothing: the scope's total `before` and `after`, what it is shared by (`basis`), how many series change, stay at zero, leave it (`series_from_zero`) and go to it (`series_to_zero`), the other edits of the same scope, and the `seq` that these numbers have.
2. `POST …/adjustments` makes it: `operation` (`set_total`, `delta` or `scale`), `value`, `scope` (levels and codes, as the grid's filters; empty for the whole plan), `first` and `last`, `rule` (`proportional`, the default, `equal` or `reference`, with its `reference_periods`: [planning engine §5.1](05-planning-engine.md#51-disaggregation)), `reason`, and `base_seq`, the `seq` its author saw. Send an `Idempotency-Key`. It answers `202` with the edit, `pending`, and `unseen`, the later edits of the same scope that it applies on top of.
3. A `set_total` over such edits is `409 adjustment_stale`. The problem adds `current`, the scope's total after the edits up to `seq`, and `adjustments`, the later edits.
4. `POST …/adjustments/{adjustment_id}:undo`, with a `reason`, takes an edit back: `202` with a new edit, `undo`, that names it in `undoes`. While later edits of the same scope stand on it, it is `409 adjustment_built_on`, whose problem adds them as `adjustments`; undo those first. While one is being applied, `409 adjustments_pending`.
5. `GET …/adjustments` lists the edits, the newest first, with how each ended. `grid:query` answers `consensus` beside `values`, with the `seq` it has and whether later edits are `pending`.
6. `POST /v1/plan-versions/{plan_version_id}:copy` (#433), with a `name`, makes a new draft with the edits of this version, in any state, and answers `201` with it. A `run_id` puts them on another run: the published one of the same scope, else `409 run_not_published` or `422 run_of_another_scope`. Send an `Idempotency-Key`. The edits are applied in the background, as above. `409 adjustments_pending` while this version has edits to apply.
7. `GET …/carried-adjustments` reports on the edits of such a draft: those that failed, those shared by another `basis` than in the earlier version, and those whose effect, `delta`, differs from `delta_before`, that of the earlier version, by more than `threshold` of it (0.1 by default). `409 adjustments_pending` until all of them are applied ([planning engine §5.4](05-planning-engine.md#54-replay-on-a-new-base)).
8. `POST …/locks` (#506) locks cells: `scope`, `first`, `last` and `demand_type` as of an edit, `base_seq` and a `reason`. It answers `202` with an event of the same list, `lock`. `POST …/locks/{lock_id}:unlock`, with a `reason`, takes it away, and `GET …/locks` lists those in force. An edit leaves locked cells as they are: `409 scope_locked` when it has no other, and `409 locks_exceed_total` for a total under what they have, which the problem adds as `locked` ([planning engine §5.6](05-planning-engine.md#56-locks)).
9. `POST /v1/plan-versions/{plan_version_id}/grid:locks` takes a request of `grid:query`, its cursor included, and answers how many series of each cell are `locked`, and how many are `partly`, in some of the forecast's periods that the column adds up. Only rows with one are in it. It is a request of its own, so the numbers do not wait for it.
10. `POST /v1/plan-versions/{plan_version_id}/locks:query` (#520) takes cells as an edit names them (`scope`, `first`, `last`, `demand_type`) and answers the locks in force that hold any of them, as `GET …/locks` gives them, at whatever level they were made. They are all in one answer, since a version has at most 200.

The comments on a plan version ([planning engine §5.7](05-planning-engine.md#57-comments), #108):

1. `POST …/comments` writes one: `text`, the `mentions` that it names, and one of `cell`, `adjustment_id` and `reply_to`. It answers `201` with the `id` alone, since an answer is kept for a day for a request that is repeated. Send an `Idempotency-Key`.
2. `POST …/comments:query` reads those on a `cell`, on an `adjustment_id` or on the whole version, the newest first, each with how many `replies` it has. `GET …/comments/{comment_id}/replies` reads those, the oldest first. `GET …/comments/{comment_id}` reads one comment or reply, such as the one that a notice names (#509).
3. `DELETE …/comments/{comment_id}` deletes one.
4. `POST …/grid:comments` counts the comments on the cells of some rows of a `grid:query`, named by their `codes`.
5. `GET …/people?q=` finds whom to mention by the start of their address, 10 at most. With `may_approve=true` it finds only those who may approve stages, the owners that a demand review can have (#525). It needs `comments.write`.

`GET /v1/plan-versions/{id}/fva?hierarchy=product&level=2` answers the forecast value added of a frozen plan ([planning engine §6](05-planning-engine.md#6-forecast-value-added-fva), #32): the error of the forecast and of the plan, and what the edits of each adjuster took from it, in units and as a percentage of what was sold, in all and by period. Without `hierarchy`, each series counts on its own. A plan with several demand types needs `demand_type` (`422 demand_type_required`), and a level it does not have is `422 invalid_grid_query`. Until a plan is compared, `measured_at` is null and the lists are empty; `awaits` says why, and `expected_from` from when on there can be a result (#543). Only a caller with `plans.publish` gets every adjuster by name; an API key gets `adjusters: null`.

The demand review of a plan version ([planning engine §2.1](05-planning-engine.md#21-demand-review), #110):

1. `PUT …/demand-review` with `owners`, their user ids, and `due_at`, a time with its zone, gives a draft one or changes it. The same request again changes nothing.
2. `GET …/demand-review` answers the owners, each with `signed_at` once their sign-off counts, whether it is `overdue`, and the `seq` that a sign-off names. `404 demand_review_not_found` for a plan that has none.
3. `POST …/demand-review:sign-off` with that `seq` signs it off, as one of the owners. It takes the plan version's `ETag` in `If-Match`, as every move does; the `GET` has it. The last owner's answer has `plan_status` `in_review`.

An API key can do none of this.

S&OP cycles ([planning engine §7](05-planning-engine.md#7-sop-cycle), #45). It says who may do what, and what holds a stage:

1. `POST /v1/sop-cycles` with `scope`, `month` (`2030-03`) and `stages`, each of the five with its `owners` and `due_at`, makes one. `GET /v1/sop-cycles` lists them, the newest first, by `scope` and `status`. `GET /v1/sop-cycles/{id}` has the stages, the tasks and the newest 50 passes and reopenings. Every route below answers this too.
2. `PUT …/plan` with `plan_version_id` gives it its plan, and `PUT …/stages/{stage}` sets other owners or another deadline.
3. `POST …/stages/{stage}:complete` passes the current stage; `publish`, the last one, publishes the plan. `POST …/stages/{stage}:reopen` with a `reason` goes back, and `POST …:cancel` ends the cycle.
4. `POST …/tasks` with `stage`, `title`, `assignee` and, if wanted, `due_at` makes a task. `PATCH …/tasks/{task_id}` changes what it names. `:complete`, `:reopen` and `:cancel` move it.

What changes the cycle, its plan or a stage takes the cycle's `ETag` in `If-Match`. A change of a task changes that `ETag` too, so an owner passes only a stage whose tasks they saw; the change itself needs no `If-Match`. An API key can do none of this: the answers have the addresses of people.

Later: imports for agents and connectors with load modes (`full` / `incremental` / `append`) and multipart URLs for large files, and small pushes (≤ 10,000 rows) as JSON (`POST /v1/imports:inline`).

### 4.1 SCIM

A company's directory provisions its people at `/v1/scim/v2` with an API key that holds `scim.provision` ([security §2.2](08-multi-tenancy-and-security.md#22-provisioning-by-a-tenants-own-directory-scim), [ADR-0033](../02-adr/0033-provision-people-over-scim.md)). It follows RFC 7643 and 7644 and not the conventions of §3 where the two differ: bodies and errors are `application/scim+json` in SCIM's own shape, also for a `401`, `413` or `429`, and a repeated `POST` answers `409` with `scimType: uniqueness` instead of taking an `Idempotency-Key`.

| Supported                                              |                                                                                                                                                                       |
| ------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `/Users`                                               | `GET` with `filter`, `startIndex`, `count`; `POST`; `GET`, `PUT`, `PATCH`, `DELETE` of one                                                                            |
| `/ServiceProviderConfig`, `/ResourceTypes`, `/Schemas` | `GET`                                                                                                                                                                 |
| Attributes                                             | `userName`, `externalId`, `active`, `name.givenName`, `name.familyName`, `displayName`, one address in `emails`. Others of the standard schemas are taken and dropped |
| Filters                                                | `eq`, joined by `and`, on `id`, `userName`, `externalId`, `active` and `emails.value`                                                                                 |
| `PATCH`                                                | `add`, `replace`, `remove`, with a path or an object of values, at most 100 operations, all or none                                                                   |
| `attributes`, `excludedAttributes`                     | On every answer with a user                                                                                                                                           |

A body has at most 64 KB. Refused: `/Groups`, `/Bulk`, `/Me` and `/.search` with `501`, any other filter with `400 invalidFilter`. There is no sorting, no `ETag` and no change of password. What a `PUT` leaves out is cleared, but for `active`, which stays as it is. `active: false` means that the end of the access was asked for; when it cannot be done, the user reads as `active: true`.

## 5. Events: WebSocket and webhooks

| Event                                | Payload highlights                         |
| ------------------------------------ | ------------------------------------------ |
| `forecast_run.completed` / `.failed` | run_id, config, accuracy summary           |
| `batch.committed` / `.quarantined`   | batch_id, entity, DQ summary               |
| `plan_version.updated`               | live only: the state of the version (§5.2) |
| `plan_version.published`             | plan_version_id, cycle                     |
| `recommendation.created`             | count, total value, link                   |
| `sop_stage.overdue`                  | cycle, stage, owners                       |

- **WebSocket** (`wss://…/v1/events`, §5.2): what people have open, live. Its first topic is the plan version (#109).
- **Webhooks** ([#133](https://github.com/VoryxalSoftworks/project-horizon/issues/133)): HTTPS endpoints registered per tenant, for `forecast_run.completed`, `forecast_run.failed` and `plan_version.published`. The other events of the table come with the features that write them.

### 5.1 Webhooks

A tenant admin registers a URL with `POST /v1/webhooks` (`url`, `events`). The URL is `https://` in lower case, on port 443, with a public DNS name. The answer carries the signing secret, only there. `GET /v1/webhooks` lists the endpoints, `DELETE /v1/webhooks/{id}` removes one with its log, `POST /v1/webhooks/{id}:rotate-secret` replaces the secret, and `POST /v1/webhooks/{id}:enable` switches on again an endpoint that was switched off because it kept failing. An endpoint is not edited: delete it and make another. An API key can do none of this.

```http
POST /in HTTP/1.1
Content-Type: application/json
Horizon-Signature: t=1798200000,v1=5257a869e7ec…

{"id":"0197f2f4-…","type":"plan_version.published","created_at":"2026-12-25T12:00:00Z","data":{"plan_version_id":"…","run_id":"…","scope":"default","version":3}}
```

`data` has `run_id` and `scope` for a run, and `plan_version_id`, `version`, `run_id` and `scope` for a plan: ids only, and less than the payloads of the table above. The receiver reads the rest through the API. `forecast_run.completed` comes when the run's results are written, which can be moments before the run is its scope's published one.

A receiver must:

1. **Check the signature.** Take `t` and every `v1` of `Horizon-Signature`. Compute the HMAC-SHA256 of `<t>.<body>`, over the raw bytes of the body, with the whole secret (`whsec_…`) as the key, in lowercase hex. Accept the request if it equals one of the `v1`, compared in constant time. For 24 hours after a rotation there are two.
2. **Refuse an old request.** Refuse a `t` more than 5 minutes from its own clock. Every attempt is signed with its own time, so a retry passes and a request that somebody recorded does not.
3. **Handle an event once.** Keep the `id` of the events it handled. The `id` stays the same in every attempt, and an event may come twice.
4. **Answer 2xx within 10 seconds,** and do slow work afterwards. Anything else is a failure, redirects included.

Delivery is at least once, and events may come out of order. After a failure the next attempts come 1, 5 and 15 minutes, then 1, 3, 6 and 12 hours later: eight in about 22 hours. `GET /v1/webhook-deliveries` (`?webhook_id=`) is the log of the last 90 days: the attempts, the last status and error code, and when the next one is due. How requests are kept from internal addresses, and when an endpoint is switched off: [security §9.2](08-multi-tenancy-and-security.md#92-webhooks). Sending a delivery again by hand is not there yet.

### 5.2 The live socket

**Implemented** (#109, `horizon.core.http.live`, `horizon.core.live`) for `plan_version:{id}`. OpenAPI has no place for a socket, so this section is its contract. Messages are JSON objects with a `type`.

| From   | `type`                     | Fields                                                                                                                                                                    |
| ------ | -------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Client | `authenticate`             | `token`: the access token. The first message, within 5 s, and again with a newer token before the old one ends                                                            |
| Client | `subscribe`, `unsubscribe` | `topic`                                                                                                                                                                   |
| Client | `presence`                 | `topic`; `at`: the cell the person is on (`path`: `hierarchy`, `level` and `code` of each level of the row; `start`: the period, or null for the row), or null; `editing` |
| Server | `ready`                    | `ends_in`: seconds until the token ends                                                                                                                                   |
| Server | `state`                    | `topic`, `pace` and the topic's own. A plan version: `seq` (its newest edit), `settled` (every edit up to it has ended), `status`, `reviewed_at`                          |
| Server | `presence`                 | `topic`, `people` (`user_id`, `email`, `editing`, `at`; 50 at most, never the reader; null: not known now), `count`                                                       |
| Server | `gone`                     | `topic`: the row was deleted                                                                                                                                              |
| Server | `error`                    | `topic`, `code`: `not_found`, `forbidden`, `too_many_topics`                                                                                                              |

- **States, not changes.** A message says how the row is, so one that is lost, late or repeated does no harm, and there is nothing to replay. `subscribe` is answered with the state now. `pace` is the seconds over which a client spreads its next read of the numbers.
- **Who.** Users only: an API key is refused. The token is verified as for a route, and is the only source of the tenant. It is never in the URL. `subscribe` needs the topic's permission (`data.read`), and a row of another tenant is `not_found`.
- **The socket ends with its token**, 5 minutes after it was issued at most, unless a newer one of the same user and tenant came. The time is checked before each message, and the permissions with each token. So whoever was removed or lost a role stops hearing as fast as they stop calling.
- **Closing codes:** 4400 a message the protocol does not have; 4401 no valid token, or not any more; 4403 a token of somebody else, or that allows less; 4429 too many sockets or messages; 1013 come back later; 1009 a message that is too large.
- **Bounds**, per process: 2,000 sockets, 1,000 a tenant, 10 a user, 5 topics a socket; messages of 16 KiB at most, 5 a second after a burst of 20. Opening a socket and each `subscribe` cost one request of the rate limits. A client that takes no message for 10 s is let go. No queue waits for a slow one: of each kind of message only the newest does.
- **Between processes.** Once a change is committed, the API publishes the row's id on the tenant's channel in Valkey, `t:{<tenant>}:live`. Each process with viewers reads the row from PostgreSQL under the tenant's row-level security, once for all of them. The message is only a hint: a wrong one causes a read inside the tenant.
- **Without the hint.** Workers have no credentials of the cache, so while a version has edits to apply it is read each second, and every 5 s after 30 s. Every open row is also read each 15 s, one query per tenant and process. So without Valkey changes arrive within 15 s, and presence is `null`.
- **Presence** is a hash per row in Valkey (`t:{<tenant>}:live:<topic>`), with one entry per socket: the user's id and the cell. An entry goes with its socket, or 45 s after the last sign of one that was lost. Addresses are read from the tenant's members and never written there.
- **The gateway in front of the API** must pass the WebSocket upgrade of `/api/v1/events`. The server pings every 20 s, so an idle timeout of a minute is enough.

## 6. Versioning and deprecation

- Major version in the path (`/v1`). Additive changes (new fields, new endpoints, new enum values documented as extensible) do not change the version.
- Breaking changes go to `/v2`, with `/v1` supported for at least **12 months** after `/v2` is generally available.
- Deprecations announced with `Deprecation` and `Sunset` headers and in the changelog.

## 7. Documentation

- **Developer portal** ([#106](https://github.com/VoryxalSoftworks/project-horizon/issues/106)): `/developers` in the web app, open to anyone, in the app's three languages. It says how to make and use an API key, and covers pages, retries, limits, errors and versions. Its list of the operations a key can call, by permission, is built from the contract, so it cannot fall behind.
- **The contract** is served next to it, at `/openapi.yaml`: the file of the repository, byte for byte. The page and the file come from the app's own origin, so the Content-Security-Policy stays as it is ([frontend §2.1](10-frontend.md#21-sign-in-and-route-guards)).
- Later: a full reference rendered from the contract, with examples in Python and TypeScript.
- Guides: "Load your sales history", "Pull the published plan into your ERP", "React to webhooks".
- A sandbox tenant with sample data for every partner and API customer.
