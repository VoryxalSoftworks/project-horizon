# Architecture Decision Records

We record every significant architecture decision as an ADR: a short document with the context, the decision, the alternatives and the consequences. ADRs are **immutable once accepted**. To change a decision, write a new ADR that supersedes the old one, and update the old one's status.

Use [`template.md`](template.md). Number ADRs sequentially. Open them as pull requests; an ADR is accepted when the pull request is merged with approval from the tech lead and at least one other engineer.

| # | Title | Status | Date |
|---|---|---|---|
| [0001](0001-record-architecture-decisions.md) | Record architecture decisions | Accepted | 2026-12-09 |
| [0002](0002-modular-monolith.md) | Modular monolith with multiple runtime roles | Accepted, amended by 0014 | 2026-12-09 |
| [0003](0003-python-backend-typescript-frontend.md) | Python backend, TypeScript frontend | Accepted | 2026-12-09 |
| [0004](0004-postgresql-system-of-record.md) | PostgreSQL as system of record, with row-level security | Accepted, amended by 0016 | 2026-12-09 |
| [0005](0005-clickhouse-and-parquet-lake.md) | Parquet lake on S3 for facts, ClickHouse as serving store | Accepted | 2026-12-09 |
| [0006](0006-temporal-workflows.md) | Temporal for workflow orchestration | Accepted | 2026-12-09 |
| [0007](0007-ray-for-distributed-ml.md) | Ray on Kubernetes for distributed ML compute | Accepted, amended by 0015 | 2026-12-09 |
| [0008](0008-forecasting-model-strategy.md) | Backtest-driven model zoo; probabilistic by default | Accepted | 2026-12-09 |
| [0009](0009-event-sourced-adjustments.md) | Event-sourced plan adjustments | Accepted, amended by 0018 and 0025 | 2026-12-09 |
| [0010](0010-aws-sa-east-1-primary-region.md) | AWS with sa-east-1 as primary region | Accepted, amended by 0017 (`sandbox` only) | 2026-12-09 |
| [0011](0011-keycloak-identity.md) | Keycloak for identity and SSO | Accepted | 2026-12-09 |
| [0012](0012-bridge-agent-in-go.md) | Bridge Agent in Go, outbound-only | Accepted | 2026-12-09 |
| [0013](0013-copilot-semantic-layer.md) | Copilot queries through a semantic layer, never raw SQL | Accepted | 2026-12-09 |
| [0014](0014-separate-ingestion-gateway.md) | Run the Bridge ingestion gateway as a separate service | Accepted | 2026-12-10 |
| [0015](0015-isolated-forecast-compute-per-run.md) | Isolated forecast compute: one tenant per Ray cluster, one cluster per run | Accepted | 2026-12-10 |
| [0016](0016-tenant-context-and-least-privilege-credentials.md) | Mint tenant context in few places; least-privilege, tenant-bound credentials | Accepted, amended by 0021, 0024, 0034 and 0036 | 2026-12-10 |
| [0017](0017-zero-cost-sandbox-on-a-portable-platform-contract.md) | Make a zero-cost `sandbox` the first environment, built on a portable platform contract | Accepted | 2026-12-10 |
| [0018](0018-reject-stale-plan-edits.md) | Reject stale absolute plan edits | Accepted, amended by 0025 | 2026-12-10 |
| [0019](0019-merge-when-ready-workflow.md) | Squash-merge green pull requests by workflow | Accepted | 2026-12-12 |
| [0020](0020-scheduled-tenant-starts.md) | Start scheduled tenant workflows from a scheduler under the API's identity | Accepted, amended by 0026 | 2026-12-13 |
| [0021](0021-operator-tenant-context.md) | Let operator commands make the tenant context they act for | Accepted, amended by 0026, 0027 and 0031 | 2026-12-17 |
| [0022](0022-agent-enrolment-and-agent-ca.md) | Enrol Bridge Agents with one-time codes and sign their certificates at the gateway | Accepted | 2026-12-20 |
| [0023](0023-identity-worker.md) | Change tenants' members through a worker that alone holds a Keycloak credential | Accepted | 2026-12-23 |
| [0024](0024-api-keys-as-a-second-credential.md) | Accept API keys as a second credential of the API | Accepted, amended by 0033 | 2026-12-23 |
| [0025](0025-keep-plan-edits-per-series.md) | Keep what an edit of a plan adds, one row per series | Accepted | 2026-12-24 |
| [0026](0026-close-a-tenant-before-erasing-it.md) | Close a tenant and wait before erasing it | Accepted, amended by 0028 | 2026-12-25 |
| [0027](0027-answer-data-subjects-with-operator-commands.md) | Answer data subject requests with operator commands and one declaration of personal data | Accepted | 2026-12-25 |
| [0028](0028-erase-a-closed-tenant.md) | Erase a closed tenant store by store, and certify it a week later | Accepted, amended by 0029 | 2026-12-26 |
| [0029](0029-clear-addresses-in-a-sealed-log.md) | Clear addresses in a sealed audit log, and keep a proof of them | Accepted | 2026-12-27 |
| [0030](0030-agent-service-accounts-and-updater.md) | Run the Bridge Agent with few rights, and update it from a separate privileged part | Accepted | 2026-12-28 |
| [0031](0031-platform-admins-and-the-admin-console.md) | Give platform admins a realm and a console process of their own | Accepted, amended by 0034 | 2026-12-28 |
| [0032](0032-sign-in-through-a-tenants-own-provider.md) | Sign in through a tenant's own identity provider, for proven domains only | Accepted, extended by 0033 | 2026-12-28 |
| [0033](0033-provision-people-over-scim.md) | Provision people over SCIM with a key that can only end and restore access | Accepted, amended by 0035 | 2026-12-29 |
| [0034](0034-support-access-approved-by-the-tenant.md) | Open a tenant's data to support only through an approval that the database checks | Accepted | 2026-12-29 |
| [0035](0035-take-roles-away-by-scim-groups.md) | Take roles away by SCIM groups, and leave giving them to the sign-in | Accepted | 2026-12-29 |
| [0036](0036-let-suppliers-in-through-a-door-of-their-own.md) | Let suppliers in through a door of their own | Accepted | 2026-12-30 |
