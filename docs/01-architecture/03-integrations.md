# 03 · Integrations

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-22 |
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
| Easy to install on Windows Server (most Protheus installations) and Linux | Single static **Go** binary; Windows service / systemd unit; MSI and `.deb` / `.rpm` installers |
| Least privilege | Uses a read-only database user the customer creates; the agent never writes to customer systems |
| Strong identity | Enrolled with a one-time code a tenant admin creates (valid 24 h), then authenticates with a **client certificate** (mTLS, ECDSA P-256 key made on the agent's machine) rotated every 30 days ([ADR-0022](../02-adr/0022-agent-enrolment-and-agent-ca.md)). **Implemented** (#34): `horizon-agent enrol` and `run` in [`apps/bridge-agent`](../../apps/bridge-agent/README.md) |
| Remote manageability without remote code execution | The agent pulls a **job plan** (signed list of SQL templates + schedules) from Horizon. It runs only templates signed by Horizon *and* approved by a tenant admin. It never runs arbitrary SQL pushed at runtime. |
| Visibility | Heartbeat every 60 s; last-run status, version and logs visible in the Horizon admin console |
| Updates | Auto-update from signed releases (cosign `sign-blob` with the release key, checked against the public key built into the agent), with a customer-controlled update window or a pinned version. **Implemented** (#34): the `agent-release` workflow publishes Windows and Linux binaries and the signed manifest on an `agent-v*` tag |
| Network constraints | Supports HTTP(S) proxies, custom CA bundles; resumable chunked uploads; local disk buffer if Horizon is unreachable |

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
    GW-->>AG: signed plan {jobs, schedules, template hashes}
    AG->>AG: verify signature, run due job against local DB (read-only)
    AG->>GW: POST /agent/v1/batches (metadata)
    GW-->>AG: batch_id + pre-signed multipart upload URLs (raw/ of this tenant only)
    AG->>S3: upload Parquet chunks (compressed, checksummed)
    AG->>GW: POST /agent/v1/batches/{id}/complete
    GW->>TMP: start IngestBatchWorkflow (signed tenant grant)
    AG->>GW: heartbeat + job status
```

### 3.3 Ingestion gateway

Agent traffic comes from inside customer networks, from machines Horizon does not control. It is the one interface with a clear reason to run behind its own network boundary and with its own credentials, so it is the one component deployed as a **separate service** from day one ([ADR-0014](../02-adr/0014-separate-ingestion-gateway.md)). Everything else, including planning, inventory and approvals, stays in the modular monolith.

| Aspect | Design |
|---|---|
| Entry point | Its own hostname (`agents.{region}.…`) and its own load balancer with **mTLS verification** against the agent CA trust store. One path, `POST /agent/v1/enrol`, asks for a certificate without requiring one: an enrolling agent has none yet, and its one-time code is the credential ([ADR-0022](../02-adr/0022-agent-enrolment-and-agent-ca.md)). The load balancer forwards the verified client certificate, URL-encoded, in one header (`HORIZON_GATEWAY_CLIENT_CERT_HEADER`) and replaces any header of that name a client sends. The gateway verifies the chain again against the agent CA (`HORIZON_GATEWAY_AGENT_CA`) on every request. The user-facing API hostname does not accept agent certificates, and the agent hostname accepts nothing else but enrolment. |
| Surface | Only `/agent/v1/*`. **Implemented** (#103): uploads (`POST /uploads` for a write-once URL, `:complete`, `GET`), `:ingest` into a dataset, `GET /batches/{id}`, and `POST /heartbeat`, the same flow as `/v1/uploads` with the agent as the audit actor (`agent`). Enrolment with a one-time code (`POST /enrol`) and certificate rotation (`POST /certificate`), #34. Plan download comes with the SQL connector, logs later. No user endpoints, no planning or forecast data, no OpenAPI page. |
| Code | A small service in the monorepo (`backend/src/horizon_gateway`), built into its own image. It may import only `horizon.core` and the ingestion module's public contracts; an import-linter contract enforces this. |
| Network | Own Kubernetes namespace; NetworkPolicy allows egress only to PostgreSQL, the S3 / KMS / STS endpoints and Temporal. It cannot reach ClickHouse, Redis, Keycloak or the `api` pods. |
| Credentials | PostgreSQL role `ingest_rt`: agents, uploads and batches, the mappings it reads, audit inserts, the ids of the snapshots a batch made, and `INSERT` only on `platform.grant_runs` (job-plan tables join with the SQL connector). The `gateway` lake identity can only write under `tenant=*/uploads/`, which is where a pre-signed upload lands; it reads nothing. Temporal: it starts ingestion workflows, each with a tenant grant it makes with the grant key. |
| Agent CA | The gateway signs agents' certificates with the agent CA key (`HORIZON_GATEWAY_AGENT_CA_KEY`, a secret of the gateway only): at enrolment, for the pending agent the code matched; at rotation, for the agent of the verified certificate. Only the CSR's ECDSA P-256 key is used; names, usage and the 30-day validity are the gateway's. Rotation keeps the old certificate working until the agent first uses the new one ([ADR-0022](../02-adr/0022-agent-enrolment-and-agent-ca.md)). |
| Plan signing | Job plans are signed by the core platform when a tenant admin approves them, with a KMS key the gateway **cannot use**. The gateway only serves plans that are already signed, so a compromised gateway cannot push new SQL to customer agents. |
| Tenant context | At enrolment, from the tenant the one-time code names, trusted only once the code's hash matches a pending agent of that tenant under RLS. Otherwise taken only from the verified client certificate: its one `urn:horizon:agent:<tenant_id>:<agent_id>` URI SAN, which enrolment signs. Inside that context the agent's record (`ingestion.agents`) must be active and name the certificate's SHA-256, so a revoked agent or a replaced certificate acts for nobody ([security §4.1](08-multi-tenancy-and-security.md#41-where-the-tenant-context-comes-from)). |
| Revocation | A tenant admin revokes an agent with `POST /v1/agents/{id}:revoke`; `GET /v1/agents` lists them for every role (#329). The gateway reads the agent's record on every request and caches nothing, so from the next request the agent's certificate, the next one a rotation signed and an unused enrolment code get `401 agent_refused`. An enrolment or a rotation at the same moment ends revoked too. What was accepted before stays: a batch finishes, and an upload URL already issued takes its one file until it expires (15 minutes), which the agent can no longer complete or ingest. A revocation is final; the server comes back as a new agent. |
| Backpressure and quotas | Per tenant, counted in PostgreSQL under a per-tenant lock (the gateway has no Valkey): 4 open uploads (a file awaited while its URL works, or a batch still staging) and 20 GiB of declared upload bytes a UTC day; over either, `429 quota_exceeded` with `Retry-After`, and nothing is recorded. Per gateway process: 120 requests a minute per agent (`429 rate_limited`), and at most 32 requests at once; the next gets `503 gateway_overloaded` with `Retry-After: 5` before any work, and the agent keeps the extract in its local buffer. All are settings (`HORIZON_GATEWAY_*`). |
| Scaling and release | Scales on connected agents and upload rate; can be released and rolled back independently of the monolith. Its deployment (chart, hostname, load balancer mTLS, NetworkPolicy, cloud identities) is a follow-up of #103. |

Customer pushes through the public API (`/v1/imports`) use user or API-key tokens and stay on the main `api`. They are authenticated like any other API call.

The agent converts query results to **Parquet** locally (columnar, compressed). This cuts upload size by 5 to 20 times compared with CSV, which matters on the slow links common at plants and distribution centres. Ingestion reads it as described in the [data platform](02-data-platform.md#23-file-upload). What a connector must send:

- a flat table, not encrypted, without nested columns;
- a day as a date, not as a timestamp. Parquet keeps the instant in UTC, so midnight in São Paulo becomes 03:00 there, and is refused rather than moved to another day;
- codes as text or whole numbers, never as floats;
- a missing value as null, never as NaN.

## 4. Outbound integrations

| Type | Mechanism | Phase |
|---|---|---|
| Plan and recommendation export to ERP | Files (CSV / XLSX) or API pull by the ERP; Bridge Agent **write-back** into a staging table the customer owns (opt-in, separate credential) | P2 |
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
