# ADR-0022: Enrol Bridge Agents with one-time codes and sign their certificates at the gateway

| | |
|---|---|
| **Status** | Accepted |
| **Date** | 2026-12-20 |
| **Deciders** | Platform and security code owners |
| **Related** | [ADR-0012](0012-bridge-agent-in-go.md) · [ADR-0014](0014-separate-ingestion-gateway.md) · [Integrations §3](../01-architecture/03-integrations.md#3-bridge-agent) · [Security §4.1](../01-architecture/08-multi-tenancy-and-security.md#41-where-the-tenant-context-comes-from) · [#34](https://github.com/VoryxalSoftworks/project-horizon/issues/34) |

## Context

A Bridge Agent authenticates with a client certificate whose URI SAN names its tenant and its id (#103). The agent hostname accepted only such certificates. An agent that is being installed has none yet, so something must give it its first one, and give it a new one before the old one ends (30 days). Three questions follow:

- How does a new agent prove which tenant it belongs to?
- Who holds the key that signs agent certificates?
- How does a rotation avoid locking an agent out when its answer is lost?

## Decision

1. **One-time codes.** A tenant admin creates an agent through the API (`POST /v1/agents`). The answer carries a code, `<tenant id>.<secret>`, with 160 random bits, valid for 24 hours. Only the secret's SHA-256 is stored, on the pending agent's row.
2. **One route without a certificate.** `POST /agent/v1/enrol` is the only gateway route that needs no client certificate. The edge asks for one on that path but does not require it; every other path stays mTLS-only. The route takes the code and a certificate signing request (CSR).
   - The gateway makes the context of the tenant the code names (`horizon_gateway.identity.enrolment_context`). Under RLS, the code's hash must match a pending agent of that tenant before anything is signed.
   - The agent becomes active and the code is spent, in the same transaction.
   - A wrong, spent, expired or revoked code gets the same `401 agent_refused`. The route is rate-limited per source address.
3. **The gateway signs.** The agent CA's private key is a secret given only to the gateway (`HORIZON_GATEWAY_AGENT_CA_KEY`).
   - Of the CSR, only its ECDSA P-256 key is used, and only when the CSR's signature proves the agent holds the private key. The private key never leaves the agent's machine.
   - The subject, the URI SAN, the client-auth usage and the validity (30 days, never past the CA's end) are the gateway's, whatever the CSR asks for.
4. **Rotation in two steps.** `POST /agent/v1/certificate`, with the current certificate, signs the next one and records it as `next_certificate_sha256`.
   - The agent's first request with the next certificate makes it current; the old one stops working there.
   - Until then both work, so an answer lost on the way changes nothing. The agent asks again, and the newer certificate replaces the unused one.
   - The agent rotates once fewer than 10 days are left.
5. **Revocation is final** (added with [#329](https://github.com/VoryxalSoftworks/project-horizon/issues/329)). A tenant admin revokes an agent through the API (`POST /v1/agents/{id}:revoke`).
   - From the next request its certificate, the next one and an unused code act for nobody. The agent's record decides, not a list of revoked certificates.
   - What the agent sent before stays, and a batch that was accepted finishes: most revocations retire a server, and stopping half-way would lose good data. The audit log names the agent of each upload and batch.
6. **The code also says who the agent is and which key to trust** (added with [#507](https://github.com/VoryxalSoftworks/project-horizon/issues/507)). The API ends the code with the agent's id and the fingerprint of the key that signs job plans: `<tenant id>.<secret>.<agent id>.<fingerprint>`.
   - A tenant admin copies the code from the API to the agent, so the gateway cannot replace these parts. The agent keeps them and sends only the first two.
   - The gateway signs the certificates. Without the ids from the code, a gateway that is taken over could name another agent in one, and the agent would then take that agent's plan. So the agent refuses a certificate, at enrolment and at rotation, that names anyone else.
   - The gateway ignores the last two parts, since an agent released before this sends the whole code. They are not secret.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| The API signs agent certificates | The CA key stays out of the internet-facing gateway | Agents would need a second hostname, against ADR-0014's one entry point for agents; rotation needs mTLS, which the API hostname refuses | A compromised gateway gains nothing from the key it does not already have (below) |
| A KMS asymmetric key signs the certificates | The key cannot be read, only used | X.509 signing through a remote signer is custom code; the gateway's identity could use the key all the same | Revisit with the production deployment (follow-up of #103) |
| Enrol with a tenant admin's token | No new credential type | A long-lived user credential on a server; the agent would act as a person | A one-time, single-purpose code is the smallest grant |
| Replace the certificate at once on rotation | One step | A lost answer leaves the agent with a certificate the gateway no longer accepts, and a site visit to re-enrol | — |

## Consequences

- **Positive:**
  - Installing an agent takes one command and a code that works once, for one day.
  - The agent's key never travels.
  - Rotation survives a lost answer.
  - A revoked agent can neither rotate nor enrol again.
- **Negative:**
  - The gateway holds the agent CA key. A compromised gateway could sign a certificate for any tenant. It gains little from that, though: such a certificate acts only after the gateway's own database role records its SHA-256, and that role can already act for any agent's tenant. The job-plan signing key stays out of its reach, so it still cannot push SQL to agents (03 §3.3).
  - The agent hostname now has one path without a client certificate. The edge must apply the per-path rule exactly.
- **Follow-ups:**
  - The agent CA key in the cloud secret store, and the edge's per-path rule, with the gateway's deployment.
  - Agent installers and the service units. Done in #327 ([ADR-0030](0030-agent-service-accounts-and-updater.md)).
  - Listing and revoking agents in the admin console. The API does both (#329); the screen is still to come.
