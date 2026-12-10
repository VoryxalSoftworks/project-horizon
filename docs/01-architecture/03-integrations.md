# 03 · Integrations

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-09 |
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
| Strong identity | Enrolled with a one-time token, then authenticates with a **client certificate** (mTLS) rotated every 30 days |
| Remote manageability without remote code execution | The agent pulls a **job plan** (signed list of SQL templates + schedules) from Horizon. It runs only templates signed by Horizon *and* approved by a tenant admin. It never runs arbitrary SQL pushed at runtime. |
| Visibility | Heartbeat every 60 s; last-run status, version and logs visible in the Horizon admin console |
| Updates | Auto-update from signed releases (Sigstore / cosign), with a customer-controlled update window or a pinned version |
| Network constraints | Supports HTTP(S) proxies, custom CA bundles; resumable chunked uploads; local disk buffer if Horizon is unreachable |

### 3.2 Flow

```mermaid
sequenceDiagram
    autonumber
    participant AG as Bridge Agent
    participant API as Horizon ingestion API
    participant PG as PostgreSQL
    participant S3 as S3 raw zone

    AG->>API: GET /agent/v1/plan (mTLS)
    API->>PG: load approved job plan for agent
    API-->>AG: signed plan {jobs, schedules, template hashes}
    AG->>AG: verify signature, run due job against local DB (read-only)
    AG->>API: POST /agent/v1/batches (metadata)
    API-->>AG: batch_id + pre-signed multipart upload URLs
    AG->>S3: upload Parquet chunks (compressed, checksummed)
    AG->>API: POST /agent/v1/batches/{id}/complete
    API->>API: start IngestBatchWorkflow
    AG->>API: heartbeat + job status
```

The agent converts query results to **Parquet** locally (columnar, compressed). This cuts upload size by 5 to 20 times compared with CSV, which matters on the slow links common at plants and distribution centres.

## 4. Outbound integrations

| Type | Mechanism | Phase |
|---|---|---|
| Plan and recommendation export to ERP | Files (CSV / XLSX) or API pull by the ERP; Bridge Agent **write-back** into a staging table the customer owns (opt-in, separate credential) | P2 |
| BI | Scheduled exports to customer storage; ODBC-style read endpoint over the semantic layer (P3) | P1 / P3 |
| Webhooks | `plan_version.published`, `forecast_run.completed`, `recommendation.created`, `dq_report.failed`… | P1 |
| Collaboration | Email, Microsoft Teams, WhatsApp Business ([copilot](07-ai-copilot.md)) | P1 email, P3 others |

Write-back never writes to ERP transactional tables directly. Horizon writes **proposals** to a staging area; the ERP's own process imports them. This keeps responsibility for ERP data integrity with the customer and avoids certification issues with ERP vendors.

## 5. External data

| Data | Source (candidate) | Use |
|---|---|---|
| Brazilian national, state and municipal holidays; commercial dates (Carnaval, Dia das Mães, Black Friday, Natal) | Maintained internally as a versioned dataset | Calendar features (P1) |
| Weather (historical + forecast) | A commercial weather API with Brazilian coverage, aggregated to municipality / state | Driver for weather-sensitive categories (P2) |
| Macro indicators (IPCA, IBC-Br, retail sales, FX) | Public sources (IBGE, Banco Central SGS API) | Optional drivers for monthly horizons (P2) |

External series are stored once in a shared (non-tenant) area and joined at feature-build time. Tenant data never flows into shared datasets.
