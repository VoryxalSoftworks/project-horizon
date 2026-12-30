# 03 · Integrations

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-27 |
| **Related** | [Data platform](02-data-platform.md) · [ADR-0012](../02-adr/0012-bridge-agent-in-go.md) · [API design](09-api-design.md) |

Integration is where planning projects die. Our target is **14 days from contract to first backtested forecast**. That is only possible if connecting the ERP is a product, not a project.

---

## 1. Integration paths

```mermaid
flowchart LR
    subgraph OnPrem["Customer network"]
        DB[("ERP database<br/>SQL Server / Oracle /<br/>PostgreSQL / Progress")]
        FS["File share<br/>CSV / XLSX"]
        AG["Bridge Agent"]
        DB --> AG
        FS --> AG
    end
    subgraph Cloud["Cloud ERPs & apps"]
        S4["SAP S/4HANA (OData)"]
        B1["SAP Business One<br/>(Service Layer)"]
        PRT["TOTVS Protheus REST"]
        SK["Sankhya API"]
        OM["Omie / Bling API"]
    end
    subgraph Horizon
        GW["Ingestion API"]
        CON["Connector runtime<br/>(worker)"]
        UP["Upload UI"]
        PUB["Public REST API"]
    end

    AG -- "HTTPS, mTLS, outbound only" --> GW
    CON -- "pull on schedule" --> S4 & B1 & PRT & SK & OM
    UP --> GW
    PUB --> GW
```

| Path | Best for | Phase |
|---|---|---|
| **File upload** (CSV / XLSX with mapping wizard) | Trials, first data look, small customers | P0 |
| **Bridge Agent + SQL templates** | On-premise ERPs; the most common case in Brazil | P1 |
| **Cloud connectors** (pull) | ERPs that expose APIs | P1 (Protheus, SAP B1) → P2 (S/4HANA, Sankhya, Omie, RM / Datasul) |
| **Public API** (push) | Customers with an integration team or an iPaaS | P1 |
| **SFTP drop** | Legacy batch exports | P1 (via Bridge Agent or hosted SFTP in P2) |

## 2. Connector framework

All connectors run in the `worker` role and implement one interface:

```python
class Connector(Protocol):
    kind: ClassVar[str]                       # "totvs_protheus", "sap_b1", ...
    entities: ClassVar[set[CanonicalEntity]]  # entities it can deliver

    def check(self, cfg: ConnectorConfig) -> CheckResult: ...
    def discover(self, cfg: ConnectorConfig) -> list[SourceObject]: ...
    def extract(
        self, cfg: ConnectorConfig, entity: CanonicalEntity, window: ExtractWindow
    ) -> Iterator[pa.RecordBatch]: ...
```

- **Extraction yields Arrow record batches.** The runtime writes them to `raw/` as Parquet and starts the standard `IngestBatchWorkflow`. Connectors never write to curated tables directly.
- **Mappings are data, not code.** Each connector ships a *default mapping* per entity (YAML, versioned). Tenants override fields in the UI. Customisations (for example a Protheus customer field `C6_XCANAL` used as channel) are handled in mappings, not forks of the connector.
- Built on **[dlt](https://dlthub.com/)** for REST pagination, incremental state and schema inference where useful; our own code for canonical mapping and validation.
- Connector credentials are stored in **AWS Secrets Manager**, one secret per connector instance, encrypted with the tenant's KMS key. They are never returned by the API after creation.
- Each connector has a **contract test suite** run against recorded fixtures (VCR-style) in CI and against sandbox instances nightly where vendors provide them.

### 2.1 Packaged ERP knowledge

For the main Brazilian ERPs we ship **extraction templates**: SQL / API queries that know where demand lives. Examples:

| ERP | Demand source (default) | Notes |
|---|---|---|
| TOTVS Protheus | Order items (`SC6`) or invoice items (`SD2`) joined with headers (`SC5` / `SF2`), returns (`SD1` type D), products (`SB1`), stock balances (`SB2`) | Template respects deleted-record flags (`D_E_L_E_T_`) and per-branch tables (`FILIAL`); runs through the Bridge Agent against SQL Server / Oracle, or the Protheus REST API |
| SAP Business One | Orders (`ORDR` / `RDR1`), deliveries (`ODLN` / `DLN1`), invoices (`OINV` / `INV1`), credit notes, items (`OITM`), warehouses (`OITW`) | Service Layer API (cloud) or SQL via Bridge Agent (on-premise) |
| SAP S/4HANA | Sales document items, billing documents, material master, stock | Standard OData APIs; CDS views for customers who allow them |
| Sankhya | Sales notes and items, products, stock | Sankhya API |
| Omie | Orders, invoices, products, stock | REST API, rate-limited; incremental by change date |

Templates are **starting points**, reviewed with the customer's IT during onboarding. The mapping wizard shows sample rows and totals per month so the customer can check them against their own reports before anything is committed.

## 3. Bridge Agent

A small program the customer installs inside their network to read their databases and files and **push** data to Horizon. It is the main path for on-premise ERPs.

### 3.1 Requirements

| Requirement | Decision |
|---|---|
| No inbound firewall rules | The agent only makes **outbound HTTPS (443)** connections to Horizon |
| Easy to install on Windows Server (most Protheus installations) and Linux | Single static **Go** binary; Windows service / systemd unit; MSI and `.deb` / `.rpm` installers. **Implemented** (#327): the service runs under its own account, which cannot write its own binary ([ADR-0030](../02-adr/0030-agent-service-accounts-and-updater.md)) |
| Least privilege | Uses a read-only database user the customer creates; the agent never writes to customer systems |
| Strong identity | Enrolled with a one-time code a tenant admin creates (valid 24 h), then authenticates with a **client certificate** (mTLS, ECDSA P-256 key made on the agent's machine) rotated every 30 days ([ADR-0022](../02-adr/0022-agent-enrolment-and-agent-ca.md)). **Implemented** (#34): `horizon-agent enrol` and `run` in [`apps/bridge-agent`](../../apps/bridge-agent/README.md) |
| Remote manageability without remote code execution | The agent pulls a **job plan** from Horizon: a signed list of source mappings that a tenant admin approved ([§3.4](#34-source-mappings-and-job-plans)). A mapping names tables and columns and holds no SQL: the agent builds the `SELECT`. |
| Visibility | Heartbeat every 60 s; last-run status, version and logs visible in the Horizon admin console |
| Updates | Auto-update from signed releases (cosign `sign-blob` with the release key, checked against the public key built into the agent), with a customer-controlled update window or a pinned version. **Implemented** (#34): the `agent-release` workflow publishes Windows and Linux binaries, their packages and the signed manifest on an `agent-v*` tag. An installed agent is updated by a separate part with the rights to do it (#327) |
| Network constraints | Supports HTTP(S) proxies and custom CA bundles. **Implemented** (#328): large files go in parts that can be resumed, and what cannot be sent waits on local disk ([§3.2](#32-flow)) |

### 3.2 Flow

```mermaid
sequenceDiagram
    autonumber
    participant AG as Bridge Agent
    participant GW as Ingestion gateway
    participant PG as PostgreSQL
    participant S3 as S3 raw zone
    participant TMP as Temporal

    AG->>GW: GET /agent/v1/plan (mTLS)
    GW->>PG: load approved, already-signed job plan for this agent
    GW-->>AG: signed plan {jobs: approved mappings, schedules}
    AG->>AG: verify signature, run due job against local DB (read-only)
    AG->>GW: POST /agent/v1/batches (metadata)
    GW-->>AG: upload id + pre-signed upload URLs (uploads/ of this tenant only)
    AG->>S3: upload the Parquet file, whole or in parts
    AG->>GW: POST /agent/v1/batches/{id}/complete
    GW->>TMP: start IngestBatchWorkflow (signed tenant grant)
    AG->>GW: heartbeat + job status
```

**When it cannot be sent** (#328):

- **What waits.** An extract that gets `429` or a `5xx`, or no answer, is kept in `queue/` in the agent's data folder. An answer that sending again cannot change, such as another `4xx` or a rejected file, drops it with an error in the log.
- **Order.** The running agent sends one extract at a time, the oldest first, because a later one may replace the rows of an earlier one. One that keeps failing by itself, ten times, holds up only its own dataset after that.
- **When it tries again.** After 5 seconds, then twice as long each time up to 15 minutes, and never before `Retry-After`. The wait is saved, so a restart does not shorten it.
- **Bounds.** 5 GiB and 7 days, unless `buffer` in `agent.json` says otherwise. At a bound the oldest extract is dropped first, with a warning in the log. The rows then reach Horizon only when the source is read again.
- **Customer data on disk.** The queue has the access list of the data folder: the agent's account, SYSTEM and administrators, or mode 0700 on Linux. The agent does not encrypt it: the key would be in the same folder. An extract is deleted once its batch is accepted. A new enrolment empties the queue, and each extract names the tenant and the agent it was read for, so none goes to another tenant.

**Large files.** A file above 16 MiB goes in parts of 16 MiB. The agent asks for each part's URL when it is about to send it, and saves what the store answered. After a broken link or a restart it goes on from the first part that is missing, for up to 72 hours. The parts become one object, written once, when the agent completes the upload. Parts that are never joined are no object, and nothing reads them: the agent has the gateway delete them when it drops the extract, and the store removes any that are left after 7 days ([data platform §6](02-data-platform.md#6-data-lifecycle-and-retention)).

### 3.3 Ingestion gateway

Agent traffic comes from inside customer networks, from machines Horizon does not control. It is the one interface with a clear reason to run behind its own network boundary and with its own credentials, so it is the one component deployed as a **separate service** from day one ([ADR-0014](../02-adr/0014-separate-ingestion-gateway.md)). Everything else, including planning, inventory and approvals, stays in the modular monolith.

| Aspect | Design |
|---|---|
| Entry point | Its own hostname (`agents.{region}.…`) and its own load balancer with **mTLS verification** against the agent CA trust store. One path, `POST /agent/v1/enrol`, asks for a certificate without requiring one: an enrolling agent has none yet, and its one-time code is the credential ([ADR-0022](../02-adr/0022-agent-enrolment-and-agent-ca.md)). The load balancer forwards the verified client certificate, URL-encoded, in one header (`HORIZON_GATEWAY_CLIENT_CERT_HEADER`) and replaces any header of that name a client sends. The gateway verifies the chain again against the agent CA (`HORIZON_GATEWAY_AGENT_CA`) on every request. The user-facing API hostname does not accept agent certificates, and the agent hostname accepts nothing else but enrolment. |
| Surface | Only `/agent/v1/*`. **Implemented** (#103): uploads (`POST /uploads` for a write-once URL, `:complete`, `GET`), in parts with `in_parts` (`POST /uploads/{id}/parts/{n}` for each part's URL, `:abort`, #328), `:ingest` into a dataset, `GET /batches/{id}`, and `POST /heartbeat`, the same flow as `/v1/uploads` with the agent as the audit actor (`agent`). Enrolment with a one-time code (`POST /enrol`) and certificate rotation (`POST /certificate`), #34. `GET /plan` hands out the agent's signed job plan (#507). Logs come later. No user endpoints, no planning or forecast data, no OpenAPI page. |
| Code | A small service in the monorepo (`backend/src/horizon_gateway`), built into its own image. It may import only `horizon.core` and the ingestion module's public contracts; an import-linter contract enforces this. |
| Network | Own Kubernetes namespace; NetworkPolicy allows egress only to PostgreSQL, the S3 / KMS / STS endpoints and Temporal. It cannot reach ClickHouse, Redis, Keycloak or the `api` pods. |
| Credentials | PostgreSQL role `ingest_rt`: agents, uploads and batches, the mappings it reads, audit inserts, the ids of the snapshots a batch made, and `INSERT` only on `platform.grant_runs`. It reads source mappings and signed plans, and writes only how their last runs went. The `gateway` lake identity can only write under `tenant=*/uploads/`, which is where a pre-signed upload lands; it reads nothing. Temporal: it starts ingestion workflows, each with a tenant grant it makes with the grant key. |
| Agent CA | The gateway signs agents' certificates with the agent CA key (`HORIZON_GATEWAY_AGENT_CA_KEY`, a secret of the gateway only): at enrolment, for the pending agent the code matched; at rotation, for the agent of the verified certificate. Only the CSR's ECDSA P-256 key is used; names, usage and the 30-day validity are the gateway's. Rotation keeps the old certificate working until the agent first uses the new one ([ADR-0022](../02-adr/0022-agent-enrolment-and-agent-ca.md)). |
| Plan signing | The API signs a job plan when a tenant admin approves or pauses a mapping, with a KMS key the gateway **cannot use** (`HORIZON_PLAN_KEY`, #507). The gateway only serves plans that are already signed. If it is taken over, it can hold a new plan back, but it cannot make one. |
| Tenant context | At enrolment, from the tenant the one-time code names, trusted only once the code's hash matches a pending agent of that tenant under RLS. Otherwise taken only from the verified client certificate: its one `urn:horizon:agent:<tenant_id>:<agent_id>` URI SAN, which enrolment signs. Inside that context the agent's record (`ingestion.agents`) must be active and name the certificate's SHA-256, so a revoked agent or a replaced certificate acts for nobody ([security §4.1](08-multi-tenancy-and-security.md#41-where-the-tenant-context-comes-from)). |
| Revocation | A tenant admin revokes an agent with `POST /v1/agents/{id}:revoke`; `GET /v1/agents` lists them for every role (#329). The gateway reads the agent's record on every request and caches nothing, so from the next request the agent's certificate, the next one a rotation signed and an unused enrolment code get `401 agent_refused`. An enrolment or a rotation at the same moment ends revoked too. What was accepted before stays: a batch finishes, and an upload URL already issued takes its one file or part until it expires (15 minutes), which the agent can no longer complete or ingest. A revocation is final; the server comes back as a new agent. |
| Backpressure and quotas | Per tenant, counted in PostgreSQL under a per-tenant lock (the gateway has no Valkey): 4 open uploads (a file awaited while its URL works, or the URL of its last part, or a batch still staging) and 20 GiB of declared upload bytes a UTC day; over either, `429 quota_exceeded` with `Retry-After`, and nothing is recorded. Per gateway process: 120 requests a minute per agent (`429 rate_limited`), and at most 32 requests at once; the next gets `503 gateway_overloaded` with `Retry-After: 5` before any work, and the agent keeps the extract in its local buffer. All are settings (`HORIZON_GATEWAY_*`). |
| Scaling and release | Scales on connected agents and upload rate; can be released and rolled back independently of the monolith. Its deployment (chart, hostname, load balancer mTLS, NetworkPolicy, cloud identities) is a follow-up of #103. |

Customer pushes through the public API (`/v1/imports`) use user or API-key tokens and stay on the main `api`. They are authenticated like any other API call.

The agent converts query results to **Parquet** locally (columnar, compressed). This cuts upload size by 5 to 20 times compared with CSV, which matters on the slow links common at plants and distribution centres. Ingestion reads it as described in the [data platform](02-data-platform.md#23-file-upload). What a connector must send:

- a flat table, not encrypted, without nested columns;
- a day as a date, not as a timestamp. Parquet keeps the instant in UTC, so midnight in São Paulo becomes 03:00 there, and is refused rather than moved to another day;
- codes as text or whole numbers, never as floats;
- a missing value as null, never as NaN.

### 3.4 Source mappings and job plans

**Implemented** in the platform and in what the agent accepts ([#507](https://github.com/VoryxalSoftworks/project-horizon/issues/507)). Reading PostgreSQL is implemented too ([§3.5](#35-reading-a-database)); SQL Server and Oracle are the rest of [#104](https://github.com/VoryxalSoftworks/project-horizon/issues/104).

A **source mapping** says which table or view of a customer's database feeds which dataset, through which agent. A tenant admin (`connectors.manage`) writes it with `POST /v1/source-mappings` and approves a version of it.

| Part | What it says |
|---|---|
| `source` | The name that the customer's IT gave the database on the agent's machine. Its address, user and password stay there: no field takes them |
| `relation` | One table or view |
| `columns` | For each canonical column: a `column`, the `sum` of one, a `constant`, or `today` for a stock balance without history |
| `filters` | A column is equal to a value (`eq`), different from it (`ne`, which keeps nulls), `in` a list, or `is_null` |
| `grain`, `history_from`, `watermark`, `reread` | For datasets with periods: what one row is, the first period, the column that grows with each change, and what is read again anyway |
| `schedule`, `text_dates`, `time_zone` | When it runs, and how the source writes dates |

- **No SQL.** Names have letters, digits, `_`, `$` and `#` only, and an unknown field is refused, by the API and again by the agent. What needs a join, a function or an expression is a view that the customer's DBA makes, and can read before making it.
- **Versions.** Each change is a new version, and a version never changes: the API's database role cannot update one. The agent goes on with the approved version until another is approved. An earlier version can be approved again.
- **One owner.** One active mapping of a tenant feeds each dataset and grain, since two would replace each other's rows (`409 source_mapping_conflict`). Branches in separate databases need another design.
- **Limits.** 200 mappings a tenant, 50 active for an agent, 16 KB a mapping.

**The job plan** of an agent lists its approved mappings. The API signs it again in the transaction of each approval or pause. If it cannot sign, nothing changes.

- **What is signed.** The exact bytes of a JSON document that names the tenant, the agent and a version that only goes up, after the prefix `horizon/agent-plan/v1`. ECDSA P-256 with SHA-256.
- **How the agent knows the key, and who it is.** The enrolment code ends with the agent's id and the key's fingerprint. A tenant admin copies the code from the API, so it does not pass through the gateway. The agent keeps those parts and does not send them. The gateway signs the agent's certificates, so the agent also refuses a certificate that names another agent or tenant. An agent enrolled before runs `horizon-agent trust` once, with the fingerprint that `GET /v1/agent-plan-key` shows.
- **What the agent refuses.** Another key, another tenant or agent, a version below the last one it took, and anything in a job that the format does not have. It then goes on with the last plan it took. `horizon-agent plan` prints what the plan reads, on the customer's own machine.
- **What a gateway that is taken over can do.** Hold a new plan back, so that the agent goes on with the last one it took. To stop an agent at once, the customer stops the service or disables its database user.

**A batch of a job** names the mapping, the version and the window that it read. The gateway takes it only while that version is approved for that agent (`409 job_not_approved`). The commit replaces the whole window ([data platform §2.4](02-data-platform.md#24-demand-snapshots)). A stock balance of `today` has a window of that one day. Asking again for a batch that was accepted resumes it, even if the mapping changed since. The heartbeat may carry how the last run of each job went: a code and the database's error number, never its message, shown by `GET /v1/source-mappings`.

### 3.5 Reading a database

**Implemented** for PostgreSQL ([#104](https://github.com/VoryxalSoftworks/project-horizon/issues/104)), in `internal/source` and `internal/extract` of the [agent](../../apps/bridge-agent/README.md#reading-a-database).

**Who can make the agent read what.** Four limits, each set by someone else:

| Limit | Set by | Holds even if |
|---|---|---|
| The database user can read the listed tables and nothing else. The agent refuses one that is an administrator, owns the table or can change it | The customer's DBA | The agent's machine is taken |
| `sources.json`: the tables, and optionally the columns and hours | The customer's IT, on the machine | All of Horizon is taken |
| The signed plan | A tenant admin | The gateway is taken |
| A mapping has no field for SQL. The agent looks each name up in the catalogue and quotes it, and sends values as parameters | The format | A mapping is hostile |

The address, the user and the password stay in `sources.json`. A failure is logged and reported as a code of ours and the database's error number, never its message, which can quote a value.

**Whole periods.** A batch replaces everything of its grain in its window, so the agent never sends only the changed rows. The watermark finds the *periods* that changed. A run:

1. reads the largest watermark that is not in the database's future;
2. finds the periods with a row at or above the last mark less the overlap, without the mapping's filters, so that a row just cancelled marks its period;
3. adds the last few periods (`reread`) and those since the last run. Only periods that have ended are read;
4. reads them whole, grouped by the database, and compares each with the digest of what it sent before;
5. sends the windows with a period that changed. Between two full reads that is at most 4 stretches, each cut at a year, since each batch is a version of the history;
6. saves the new mark once every batch is `committed`.

| Case | What happens |
|---|---|
| Two rows at the mark, or a transaction that commits late | They are read again through `>=` and the overlap, and replaced, not added |
| A deleted row, or one moved to another period | Nothing marks where it was. The last periods find it, or the full read, every 7 days by default |
| The agent stops half-way | The mark did not move. A batch that was on its way is waited for first, so an old one is never committed over a new one |
| A period has under half of its rows and lost more than 10, or the source answers nothing | `rows_dropped`: nothing is sent, since a lost right or a broken view looks the same. A new approval accepts the numbers |
| A new version, a new approval, or a lost state | Everything since `history_from` is read and sent again, periods without a row too: Horizon may hold rows of them from before |
| Hierarchy files | Sent at each run, changed or not: Horizon loads levels, nodes and leaves together, once a new one of each is there |
| A period lost all its rows, and no other changed | It goes in one window with the closest period that has some, because a batch without a row fails |

**Full reads** go a year at a time, and go on where they stopped when the allowed hours end. Each window is read in a snapshot of its own, and the connection is closed before the file is sent: a transaction that stayed open meanwhile would keep the customer's database from cleaning up. What changes between two windows is above the mark of the run, so the next run reads it.

**Not queued.** What a job read does not go to `queue/`, where it could be dropped or grow old. It is tried again for an hour, and then the database is read again later. A job waits while an extract of its dataset is in the queue.

**Types.**

| Canonical | PostgreSQL | Refused |
|---|---|---|
| Date | `date`, `timestamp`; `timestamptz` with the mapping's `time_zone`; `YYYYMMDD` text with `text_dates` | Other text, infinity |
| Number | Whole numbers, `numeric`, `real`, `double precision`. Added up exactly, then the nearest double | NaN, infinity, numbers as text |
| Code or text | Text types, without the blanks at the end and by exact bytes; whole numbers; `numeric` with whole values | Floats, dates, binary |

**Scale.** Rows are streamed to the file and never held. Measured on a development PC with a table of 20 million rows, all of them in one window of 500,000 items by week: 32 s for the whole run, a file of 154 MB, and at most 137 MB of memory in the agent. A file that would pass 480 MB is read again in two halves.

## 4. Outbound integrations

| Type | Mechanism | Phase |
|---|---|---|
| Plan and recommendation export to ERP | Files (CSV / XLSX) or API pull by the ERP. **Implemented** for purchases ([#46](https://github.com/VoryxalSoftworks/project-horizon/issues/46), [inventory §6](06-inventory-optimization.md#6-replenishment-suggestions-p2)): a release is a fixed list, each line has the id of its suggestion, and no suggestion is in two. Transfers have releases of their own ([#127](https://github.com/VoryxalSoftworks/project-horizon/issues/127)). Bridge Agent **write-back** into a staging table the customer owns (opt-in, separate credential) | P2 |
| BI | Scheduled exports to customer storage; ODBC-style read endpoint over the semantic layer (P3) | P1 / P3 |
| Webhooks | `forecast_run.completed`, `forecast_run.failed` and `plan_version.published` ([#133](https://github.com/VoryxalSoftworks/project-horizon/issues/133), [API §5](09-api-design.md#5-events-websocket-and-webhooks)); later `recommendation.created`, `dq_report.failed`… | P2 |
| Collaboration | Email, Microsoft Teams, WhatsApp Business ([copilot](07-ai-copilot.md)) | P1 email, P3 others |

Write-back never writes to ERP transactional tables directly. Horizon writes **proposals** to a staging area; the ERP's own process imports them. This keeps responsibility for ERP data integrity with the customer and avoids certification issues with ERP vendors.

## 5. External data

| Data | Source (candidate) | Use |
|---|---|---|
| Brazilian national, state and municipal holidays; commercial dates (Carnaval, Dia das Mães, Black Friday, Natal) | National and state: the `holidays` package. Municipal: a versioned file in the code, by IBGE code, starting with the state capitals. Commercial dates: rules in the code ([forecasting engine §5.1](04-forecasting-engine.md#51-features-for-global-models)) | Calendar features (P1) |
| Weather (historical + forecast) | A commercial weather API with Brazilian coverage, aggregated to municipality / state | Driver for weather-sensitive categories (P2) |
| Macro indicators (IPCA, IBC-Br, retail sales, FX) | Public sources (IBGE, Banco Central SGS API) | Optional drivers for monthly horizons (P2) |

External series are stored once in a shared (non-tenant) area and joined at feature-build time. Tenant data never flows into shared datasets.
