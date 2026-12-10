# ADR-0001: Record architecture decisions

| | |
|---|---|
| **Status** | Accepted |
| **Date** | 2026-12-09 |
| **Deciders** | Tech lead, founding engineers |

## Context

Horizon is designed by a small team that will grow quickly. Decisions made now (data stores, tenancy, ML stack) will shape the product for years. New engineers need to understand *why* the system looks the way it does, not only *what* it looks like, so they do not reopen settled questions or break assumptions they cannot see.

## Decision

We keep Architecture Decision Records in `docs/02-adr`, using [Michael Nygard's format](https://cognitect.com/blog/2011/11/15/documenting-architecture-decisions) adapted in [`template.md`](template.md). Any decision that is expensive to reverse, affects more than one module, or changes a quality attribute needs an ADR.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Decisions in a wiki | Drifts from the code; no review process |
| Decisions in pull request descriptions only | Hard to find later; no single index |
| No formal record | Knowledge lives only in people's heads |

## Consequences

- Positive: shared, reviewable history of decisions; faster onboarding.
- Negative: small writing overhead for every significant decision.
- Follow-up: the architecture documents link to ADRs instead of repeating their reasoning.
