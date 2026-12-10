# Contributing

Thanks for working on Horizon. This repository is private and proprietary to Voryxal Softworks.

## Before you start

1. Read the [architecture overview](docs/01-architecture/00-overview.md) and the [coding standards](docs/03-engineering/coding-standards.md).
2. Check open issues and ADRs. If your change affects a decision recorded in an ADR, discuss it first.

## How to contribute

1. Create a short-lived branch from `main`: `feat/<topic>`, `fix/<topic>`, `docs/<topic>`, `chore/<topic>`.
2. Use [Conventional Commits](https://www.conventionalcommits.org/) for commit messages.
3. Keep pull requests small and focused; fill in the pull request template.
4. Update documentation in the same pull request when behaviour or architecture changes.
5. Significant or hard-to-reverse decisions need an ADR ([template](docs/02-adr/template.md)).
6. Every pull request needs green CI and at least one approving review (two for `core/`, `identity`, `migrations/` and `infra/`).

See the full [development workflow](docs/03-engineering/development-workflow.md).

## Documentation style

- Write in plain, direct English. Short sentences. Define terms on first use or link to the [glossary](docs/glossary.md).
- Each document starts with a metadata table (status, last reviewed, related documents).
- Diagrams are Mermaid, embedded in Markdown.
- Mark assumptions and estimates as such.

## Security

Never commit secrets or customer data. Report vulnerabilities as described in [SECURITY.md](SECURITY.md).
