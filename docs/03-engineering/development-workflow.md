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

Implemented today in `.github/workflows/ci.yml`: `backend` (ruff, format, mypy, pytest), `workbot` (the `tools/` tests), `docs` (links), `infra` (terraform fmt / validate, helm lint), `secrets` (gitleaks), `preview` (image deployed with the real chart to a kind cluster + smoke checks), plus the `horizon/dependencies` and `horizon/approval` statuses from workbot. `.github/workflows/quickstart.yml` runs the README quickstart when the files it depends on change: on Linux and Windows for every such PR, and also on macOS after the merge to `main`. Locally, `uv run --project backend tools/check.py` runs the same checks. The table is the target pipeline; stages are added as the code they check appears.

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

The README quickstart works with only uv; `make` wraps the same commands. `make help` lists the targets:

| Without make | With make | Does |
|---|---|---|
| `uv sync --project backend --all-groups --locked` | `make setup` | Backend dependencies from `backend/uv.lock`; web dependencies too, once the pnpm workspace has a package |
| `uv run --project backend tools/check.py [area]` | `make check [AREA=…]` | Every check, or one area: backend, tools, web, infra, docs |
| — | `make test` · `make lint` · `make fmt` | Backend and tools tests · lint, format check and types · format and safe fixes |
| `uv run --project backend uvicorn horizon.entrypoints.api:app --reload --app-dir backend/src` | `make api` | FastAPI with reload |

`tools/check.py` is the one check command for people, agents and CI parity. It runs ruff, the formatter check, mypy and pytest for the backend, the `tools/` tests (workbot, `check.py`, repository layout), each web package's `lint`, `typecheck` and `test` scripts, `terraform fmt` and the link check, and prints only what fails. A tool that isn't installed locally (terraform, lychee, pnpm) is reported as skipped, and so is an area with nothing to check yet; CI always runs them. Each new area (the web app, the Go bridge agent) adds its checks there.

Workspaces: Python uses one uv workspace rooted in `backend/` (`backend/pyproject.toml`, `backend/uv.lock`). TypeScript uses the root pnpm workspace (`pnpm-workspace.yaml`: `apps/*`, `packages/*`). Optional pre-commit hooks are described in [CONTRIBUTING](../../CONTRIBUTING.md#optional-pre-commit).

### Synthetic data

`make seed` (or `uv run --project backend python -m horizon.synthetic`, `--help` for every option) writes a deterministic dataset to `data/synthetic/`. The generator (`backend/src/horizon/synthetic/`) produces realistic demand (trend, yearly seasonality, Brazilian national holidays, Black Friday and year-end peaks, promotions, smooth, erratic, intermittent and lumpy series, stockouts) so the whole stack, including forecasting, can be exercised on a laptop. It reads no input and uses no network. Its libraries (`numpy`, `pyarrow`) are in the backend's `synthetic` dependency group, part of `dev`, so the API image does not ship them; production code never imports the package (a test checks it).

| Profile | Series × history | Time | Disk |
|---|---|---|---|
| `tiny` | 200 × 2 years | < 1 s | ~3 MB |
| `default` | 20 000 × 3 years | ~7 s | ~400 MB |
| `large` | 200 000 × 3 years | ~70 s | ~4 GB |

Measured on a laptop (Windows, Python 3.14). Memory stays around 60 MB at any size: series are generated in chunks and streamed to disk. `--series`, `--years`, `--bucket week|month` and `--seed` override a profile; sizes are capped at 200 000 series and 10 years.

| Output | What it holds |
|---|---|
| `canonical/` | The upload format, CSV and Parquet: `items`, `locations`, `customers`, `channels`, `hierarchy_levels`, `hierarchy_nodes` (product hierarchy with 8 levels, location 4, customer 3, channel 2) and `demand_history` at item × location × customer × channel × period. A missing period has no row; `observation_state` is `observed` (recorded zeros included) or `censored` ([domain model §4.1](../01-architecture/01-domain-model.md#41-grain-and-observation-states)). Provisional until the canonical data model item fixes the format. |
| `erp/` | A Protheus-style extract, one CSV per entity (`SB1`, `SM0`, `SA1`, `SD2`): missing periods have no row, recorded zeros have a zero row, stockout periods carry the censored quantity |
| `truth/truth.parquet` | Every series-period with its true demand, state (`inactive`, `observed`, `recorded_zero`, `missing`, `censored`), demand class, promotion and holiday flags: the answer key for data quality and forecasting tests |
| `manifest.json` | Profile, seed, grain, row counts and a SHA-256 per file. Written last: a directory without it is incomplete |

The ERP extract maps to the canonical files as follows. The upload workflow ([#16](https://github.com/VoryxalSoftworks/forecasting-saas-project/issues/16)) can test its mapping against it:

| ERP file · column | Canonical file · column | Note |
|---|---|---|
| `SB1` · `B1_COD`, `B1_DESC`, `B1_UM`, `B1_PRV1` | `items` · `item_code`, `description`, `uom`, `unit_price` | |
| `SB1` · `B1_GRUPO` | `items` · `product_line_code` | Only the lowest product level; the upper levels are not in the ERP |
| `SM0` · `M0_CODFIL`, `M0_FILIAL` | `locations` · `location_code`, `name` | `M0_CIDENT`, `M0_ESTENT`: city and state names |
| `SA1` · `A1_COD`, `A1_NOME` | `customers` · `customer_code`, `name` | `A1_LOJA` is always `01`; `A1_SATIV1` is the segment |
| `SD2` · `D2_FILIAL`, `D2_COD`, `D2_CLIENTE`, `D2_XCANAL` | `demand_history` · `location_code`, `item_code`, `customer_code`, `channel_code` | `D2_XCANAL` is a custom field: Protheus has no standard channel column |
| `SD2` · `D2_EMISSAO` | `demand_history` · `period_start` | `YYYYMMDD` text, the start of the period |
| `SD2` · `D2_QUANT`, `D2_TOTAL` | `demand_history` · `quantity`, `value` | A period with no `SD2` row is `missing`, not zero |

The same profile and seed give byte-identical files; the chunk size changes memory use, not the output. A non-empty output directory is refused unless `--overwrite` (which `make seed` passes), and even then only if the generator created it (it holds a `.horizon-synthetic` marker); only the generator's own files are replaced, and sub-directories that are symbolic links are refused.

### After the local stack

Planned in [#70](https://github.com/VoryxalSoftworks/forecasting-saas-project/issues/70). Until it lands, these targets stop with a message naming the issue:

```bash
make up              # postgres, clickhouse, valkey, minio, temporal, keycloak, mailpit (Docker Compose)
make down            # stop the stack
```
