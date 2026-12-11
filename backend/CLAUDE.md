# backend

- New module: `make module NAME=<name>` copies `templates/module/`. Layout: `src/horizon/modules/<name>/` with `api.py` (the only file other modules may import), `domain/` (pure, no I/O), `application/`, `infrastructure/`, `http/`, `workflows/`. `core/` imports no module (repository-structure §2).
- Test first: write the failing test from an acceptance criterion, then the code. Name tests after the behaviour (`test_query_without_tenant_fails_closed`).
- Unit tests need no network. Integration tests are marked `@pytest.mark.integration` and use the local stack, never mocks of PostgreSQL or ClickHouse.
- Typed everywhere (`mypy --strict`). No `Any` in public signatures, no bare `except`.
- Logs are structured. Never log business values or personal data.
