# Development Workflow

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-10 |
| **Related** | [Infrastructure §5](../01-architecture/11-infrastructure.md#5-infrastructure-as-code-and-delivery) · [Testing strategy](testing-strategy.md) · [Work management](work-management.md) · [CONTRIBUTING](../../CONTRIBUTING.md) |

---

## 1. Branching

- **Trunk-based.** `main` is always releasable. Short-lived branches (`feat/…`, `fix/…`, `chore/…`, `docs/…`), merged within a few days.
- Large features ship **behind feature flags**, merged incrementally rather than on long-lived branches.
- Branch protection on `main` (`.github/governance/rulesets/main.json`): required checks including `horizon/dependencies` and `horizon/approval`, code-owner review, linear history (squash merge). Not enforceable on the current GitHub plan; see [work management §9](work-management.md#9-what-github-does-not-enforce-on-the-current-plan).
- Every change starts from a claimed work item ([work management](work-management.md)): one owner, a 48-hour update rule, and prerequisites checked at claim, start, merge and deployment.

## 2. Commits and pull requests

- **Conventional Commits** (`feat(planning): add proportional disaggregation fallback`). The changelog is generated from them.
- Pull requests are small (guideline: < 400 changed lines excluding generated code), describe *why*, say `Closes #<work item>`, and include screenshots for UI changes.
- Every pull request gets an ephemeral **preview environment** with seeded synthetic data.
- Review checklist: correctness, tenant context and permissions, tests, telemetry, migrations backward-compatible, docs / ADR updated if needed.

## 3. CI pipeline (GitHub Actions)

Implemented today in `.github/workflows/ci.yml`: `backend` (ruff, format, mypy, pytest), `workbot`, `docs` (links), `infra` (terraform fmt / validate, helm lint), `secrets` (gitleaks), `preview` (image deployed with the real chart to a kind cluster + smoke checks), plus the `horizon/dependencies` and `horizon/approval` statuses from workbot. Locally, `uv run --project backend tools/check.py` runs the same checks. The table is the target pipeline; stages are added as the code they check appears.

| Stage | Checks |
|---|---|
| Static | `ruff`, `mypy --strict`, `import-linter`, ESLint, `tsc`, `golangci-lint`, Prettier, markdown link check |
| Security | Semgrep / CodeQL, `pip-audit`, `npm audit`, `govulncheck`, Trivy (images), Checkov (Terraform), gitleaks |
| Unit tests | pytest (backend), Vitest (web), `go test` (agent), with coverage gates on changed code |
| Contract | OpenAPI diff (breaking changes fail), generated clients up to date |
| Integration | pytest against Docker services (PostgreSQL, ClickHouse, Redis, MinIO, Temporal dev server) |
| Tenant isolation | Cross-tenant test suite ([security §4](../01-architecture/08-multi-tenancy-and-security.md#4-tenant-isolation)) |
| ML (nightly + on `ml/` changes) | Benchmark gate ([testing §5](testing-strategy.md#5-ml-evaluation-gates)) |
| Build | Multi-arch images, SBOM (Syft), cosign signature |
| E2E (on `main`) | Playwright against `sandbox` (against `dev` once AWS delivery is enabled) |

## 4. Releases

- Implemented in `.github/workflows/deploy.yml`: every merge builds the image once (amd64 + arm64) and deploys it by digest to `sandbox` ([hosting substrates](../01-architecture/13-hosting-substrates-and-sandbox.md)), then, once the `HORIZON_AWS_DELIVERY` repository variable is `enabled`, to `dev` and `staging`; a `v*` tag pushed by a maintainer promotes the same digest to `production`. Each step runs the deployment gate ([work management §5](work-management.md#5-dependencies-and-completion-evidence)) and smoke checks.
- Continuous delivery to `sandbox` (and `dev`, once on AWS) on every merge; **release train to production twice a week** (Tuesday and Thursday mornings, São Paulo time), never on Fridays or before Brazilian holidays.
- Production rollout is a canary with automatic analysis ([infrastructure §5](../01-architecture/11-infrastructure.md#5-infrastructure-as-code-and-delivery)).
- Hotfixes follow the same pipeline with an expedited approval.
- Forecasting-engine changes additionally go through **shadow runs** per tenant before activation ([forecasting §14](../01-architecture/04-forecasting-engine.md#14-model-governance)).
- Customer-visible changes are announced in the in-app changelog in PT-BR and EN.

## 5. Local development

### Today

```bash
uv sync --project backend --all-groups                     # backend dependencies, from backend/uv.lock
uv run --project backend tools/check.py [area]             # all checks, or one of: backend, workbot, infra, docs
uv run --project backend uvicorn horizon.entrypoints.api:app --reload --app-dir backend/src
```

`tools/check.py` is the one check command for people, agents and CI parity. It runs ruff, the formatter check, mypy and pytest for the backend, the workbot tests, `terraform fmt` and the link check, and prints only what fails. A tool that isn't installed locally (terraform, lychee) is reported as skipped; CI always runs it.

### After M0.1 Local foundation

Planned in [#1](https://github.com/VoryxalSoftworks/forecasting-saas-project/issues/1), [#70](https://github.com/VoryxalSoftworks/forecasting-saas-project/issues/70) and [#73](https://github.com/VoryxalSoftworks/forecasting-saas-project/issues/73); these commands don't exist yet:

```bash
make setup           # backend and web dependencies
make up              # postgres, clickhouse, valkey, minio, temporal, keycloak, mailpit (Docker Compose)
make seed            # synthetic tenant with ~20k series
make check           # wraps tools/check.py
make api             # FastAPI with reload
make worker          # Temporal worker
```

The synthetic data generator produces realistic demand (seasonality, promotions, intermittent tails, stockouts) so the whole stack, including forecasting, can be exercised on a laptop.
