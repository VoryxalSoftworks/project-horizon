# Semantic model

The metrics and dimensions that dashboards and the copilot share ([ADR-0013](../../docs/02-adr/0013-copilot-semantic-layer.md), [AI copilot §2.2](../../docs/01-architecture/07-ai-copilot.md#22-semantic-layer-the-key-safety-and-quality-control)). The API loads every `v<n>.yaml` here when it starts, and refuses to start when one is invalid. `POST /v1/metrics:query` answers questions in these names.

A definition names a source, a column of it and how it adds up. It holds no SQL: the `copilot` module has the sources and compiles the queries, but for a plan's, which the `planning` module reads as it reads the grid.

## Versions

- A query names the version it was written for.
- In a released version a name keeps its meaning and never goes away. New names may be added.
- Any other change is a new file, `v<n+1>.yaml`. The API serves both until the older one is retired, as a breaking change of the API.
- `frozen.json` holds a digest of each released definition, without its description. A test fails when one changes or goes, and prints what to add for a new name.
