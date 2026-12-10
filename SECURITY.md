# Security Policy

## Reporting a vulnerability

If you find a security issue in Horizon, **do not open a public issue**. Report it privately:

- Internal team members: use the private `#security` channel and tag the security owner.
- External researchers: use GitHub's private vulnerability reporting on this repository, or the security contact published on the company website.

Include what you found, how to reproduce it, and the potential impact. We acknowledge reports within 2 business days and give a remediation timeline after triage.

## Scope

Everything in this repository and every deployed Horizon environment. Testing against production tenants that you do not own is not allowed. Use the sandbox environment provided for testing.

## Our commitments

The security architecture is documented in [docs/01-architecture/08-multi-tenancy-and-security.md](docs/01-architecture/08-multi-tenancy-and-security.md). Incident handling, including LGPD obligations, is documented in [docs/04-operations/incident-response.md](docs/04-operations/incident-response.md).
