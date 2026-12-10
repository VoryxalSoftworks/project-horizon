# ADR-0012: Bridge Agent in Go, outbound-only

| | |
|---|---|
| **Status** | Accepted |
| **Date** | 2026-12-09 |
| **Related** | [Integrations §3](../01-architecture/03-integrations.md#3-bridge-agent) |

## Context

Many target customers run their ERP on-premise (TOTVS Protheus on SQL Server / Oracle is very common), often on Windows Server, behind firewalls that do not accept inbound connections. IT teams are wary of installing software that can be controlled remotely.

## Decision

Ship a **Bridge Agent** as a **single static Go binary** for Windows and Linux, installed as a service. It:

- connects **outbound only** over HTTPS (443) with mTLS client certificates;
- runs only **signed, tenant-approved** extraction templates (no arbitrary remote SQL);
- converts results to **Parquet** locally and uploads them through pre-signed URLs;
- auto-updates from signed releases within a customer-controlled window.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| VPN / inbound access to the customer database | Security teams resist it; fragile; customer-specific network work in every deal |
| Python agent | Needs a Python runtime on customer servers; packaging and dependency issues on Windows |
| Generic tools (for example self-hosted ETL agents) | Heavier footprint; harder to restrict to signed templates |
| Customer pushes files only | Works (and is supported), but relies on the customer's IT to build and maintain exports |

## Consequences

- Positive: easy install, small footprint, strong security posture, works through proxies.
- Negative: a second language in the stack (Go) with its own CI and release pipeline; database drivers for SQL Server, Oracle, PostgreSQL, MySQL and ODBC must be maintained and tested.
