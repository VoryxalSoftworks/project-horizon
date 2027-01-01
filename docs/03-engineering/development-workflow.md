# Development Workflow

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-30 |
| **Related** | [Infrastructure §5](../01-architecture/11-infrastructure.md#5-infrastructure-as-code-and-delivery) · [Testing strategy](testing-strategy.md) · [Work management](work-management.md) · [CONTRIBUTING](../../CONTRIBUTING.md) |

---

## 1. Branching

- **Trunk-based.** `main` is always releasable. Short-lived branches (`feat/…`, `fix/…`, `chore/…`, `docs/…`), merged within a few days.
- Large features ship **behind feature flags**, merged incrementally rather than on long-lived branches. A flag is defined in `REGISTRY` in `backend/src/horizon/modules/tenancy/domain/flags.py`: a key `<module>.<name>`, its owner (that module), an expiry date, what it switches, the environments where it is on by default, and whether a tenant admin may turn it on or off for the tenant (`PUT /v1/feature-flags/{key}`, audited). The Horizon team can decide any flag for one tenant in the [admin console](../01-architecture/09-api-design.md#the-internal-admin-console), over the tenant's choice. Backend code asks `tenancy.api.flag_enabled` (routes and worker activities alike); the web app asks `useFlag` (`apps/web/src/app/flags.tsx`), which only hides what is off. A flag past its expiry date fails the backend check, so the owner removes it once the feature has shipped, or extends it, in a reviewed change.
- Branch protection on `main` (`.github/governance/rulesets/main.json`): required checks including `horizon/dependencies` and `horizon/approval`, code-owner review, linear history (squash merge). Not enforceable on the current GitHub plan; see [work management §9](work-management.md#9-what-github-does-not-enforce-on-the-current-plan).
- Every change starts from a claimed work item ([work management](work-management.md)): one owner, a 48-hour update rule, and prerequisites checked at claim, start, merge and deployment.

## 2. Commits and pull requests

- **Conventional Commits** (`feat(planning): add proportional disaggregation fallback`). The changelog is generated from them.
- Pull requests are small (guideline: < 400 changed lines excluding generated code), describe *why*, say `Closes #<work item>`, and include screenshots for UI changes.
- Every pull request gets an ephemeral **preview environment** with seeded synthetic data.
- Review checklist: correctness, tenant context and permissions, tests, telemetry, migrations backward-compatible, docs / ADR updated if needed.

### When `main` moved on

`uv run --no-project tools/join_main.py` joins `main` into your branch. It settles what a machine can: the contracts and their clients, the version of the API, the table of test times, texts and roadmap items that both sides added, and the order of new migrations. It also makes the rows of the retention table ([02-data-platform §6](../01-architecture/02-data-platform.md)) again from what `horizon.core.retention` declares, and leaves any other conflict in that document to you. It lists the conflicts that need reading, makes no commit and pushes nothing. After you resolved those, run it with `--finish`.

What keeps the queue short:

- **The smallest pull request goes first.** Each merge makes the others join again, and a large one costs them the most.
- **At most two open pull requests of a person with a migration.** Each merge of a migration moves all the others. A third waits as a branch.
- **Say early what you change in a shared file.** Before you claim an issue, look at the open pull requests for the same module.
- **Do not wait with a finished branch for somebody else's.** Whoever is green first goes first, and the other one joins.

## 3. CI pipeline (GitHub Actions)

Implemented today in `.github/workflows/ci.yml`: `backend` (ruff, format, mypy, pytest), `integration` (integration tests against PostgreSQL, ClickHouse, Valkey, MinIO, Temporal and Keycloak service containers, in five parts; among them, every migration on an empty PostgreSQL, then down one step and up again), `coverage` (one PR comment with the backend coverage of the unit and integration tests), `workbot` (the `tools/` tests), `docs` (links), `infra` (terraform fmt / validate, helm lint), `secrets` (gitleaks), `preview` (image deployed with the real chart to a kind cluster + smoke checks), plus the `horizon/dependencies` and `horizon/approval` statuses from workbot. `.github/workflows/quickstart.yml` runs the README quickstart when the files it depends on change: on Linux and Windows for every such PR, and on macOS after the merge to `main`, or on any branch with `gh workflow run quickstart.yml --ref <branch>` (after the merge, on Linux while the repository is private, where macOS minutes count tenfold). The API contract is checked in these jobs: a `backend` test fails while `api/openapi.yaml` differs from the app, the `web` tests fail while the TypeScript client differs from the contract, and on pull requests `backend` runs [oasdiff](https://github.com/oasdiff/oasdiff) against the base branch's contract, failing a breaking change unless `info.version` (the backend's `__version__`) moves with it: major, or minor before 1.0. Regenerate both files with `make openapi`. Locally, `uv run --project backend tools/check.py` runs the same checks, except the comparison with the base branch: `--changed` runs that one, from the same file as `ci` (`tools/api_breaking.py`). The table is the target pipeline; stages are added as the code they check appears.

**Which jobs a pull request runs.** `docs`, `secrets` and `workbot` always run. The `changes` job runs [`tools/ci_scope.py`](../../tools/ci_scope.py), which skips every other job whose result the changed files cannot affect: a documentation-only pull request runs four short jobs. A path that is on no list of the script runs everything, and so does a workflow change, an error or a merge group. A skipped job counts as green for the required checks and `merge-when-ready`. When a job starts to read files of another area, take their path off that job's list.

**Which jobs a push to `main` runs.** A pull request is up to date with `main` when it merges, so the merge commit holds the files its checks already tested. The same script skips a job that is proven for those files: the job succeeded in the pull request's last green `ci` run, or that run skipped it (the change cannot affect it) and `ci` passed on `main` at the parent commit. Every other case runs the job: a direct push, a pull request merged while red or behind `main`, other files, a parent that is not green, an API error. So a green `main` still proves every job, and a change to the docs cannot turn a broken `main` green.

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
| E2E | Playwright against the `preview` environment of the pull request; later also against `sandbox` after each deploy (against `dev` once AWS delivery is enabled) |

### When `main` is red

Nobody waits for the checks of a push to `main`, so a failure there opens an issue (`.github/workflows/red-main.yml`, [`tools/red_main.py`](../../tools/red_main.py)). It is called "main is red: `<workflow>`", has the label `bug`, and names the failed jobs, the commit and the run. Whoever watches the repository gets GitHub's notification for it.

- It watches `ci`, `quickstart` and CodeQL, with one open issue for each. Later failures are added to that issue as comments, and it closes by itself when the workflow passes on `main`, also in a run by hand: `gh workflow run quickstart.yml`.
- A cancelled run counts as red, because a job over its time limit ends that way.
- The issue reports a state and is no work item, so it has no milestone or roadmap entry. The fix gets a work item of its own.
- `deploy` is not watched: its gate stops it on purpose while the prerequisites of an environment are open. Look at its runs in the Actions tab.

### What the checks cost

GitHub's runners are free while the repository is public. In a private one every job counts, rounded up to a whole minute, against the minutes the plan includes (2,000 a month on Free), and Windows and macOS minutes count several times over. So a check earns its place by what it proves, and nothing runs twice for the same files.

| Run | Before (2026-12-22) |
|---|---|
| `ci` on a pull request that touches everything | 42 to 45 |
| `ci` on `main` after the merge | 42 to 45 |
| `quickstart`, when its files change | 10 to 17 |
| Scheduled robots, a month | about 3,600 |

To keep it that way:

- **One long job beats several short ones**: each job pays its own set-up and its own rounding.
- **A test that is not about the models names one.** A forecast run computes every model unless its settings name some (`RUN_SETTINGS` in `backend/tests/migrations/test_forecast_runs.py`), which takes three times as long. One test keeps them all.
- **Test names must not change from one process to the next** (no time, random value or set order in a parameter without an `id`): `pytest -n` refuses to start otherwise.
- **A robot needs an event, not a clock.** `tools/tests/test_workflows.py` caps what the schedules may cost.

#### What makes an image large or slow

Every pull request that can affect them builds the six images on a fresh runner with four processors, and nothing is kept from an earlier run. The `preview` job then waits for the slowest image, the worker's. Its summary shows the seconds of each part and the size of each image: look there before and after you add a dependency.

Where the time goes in the worker's image, measured on 2026-12-30 in `deploy` builds, and the last row in the `preview` job (127 packages, about 515 MB to download):

| Step | Seconds | Grows with |
|---|---|---|
| Download | 8 to 12 | Little: the network is fast |
| Compile to bytecode | 22 to 40 | **The number of Python files** (17,686), with what the package itself needs |
| Copy into the final stage | 17 to 22 | **The unpacked size**, which PyTorch leads |
| Load into the cluster | 30 to 84 for all images together, before #609 | The unpacked size |

- **Add a package to the group that needs it.** `dependencies` go into every Python image; `ml` and `foundation` only into the worker's; `dev` into none.
- **Look at what comes with it:** `uv tree --project backend --package <name>`. A small package can bring many.
- **Never take the default PyTorch.** It brings several GB for graphics cards. `backend/pyproject.toml` pins the index of the CPU build.
- **Never write a file twice.** uv links the packages from its cache (`UV_LINK_MODE=hardlink`), because both are in one layer. `copy` added 17 to 19 seconds. A cache mount is another file system, where uv has to copy again.
- **The job's Docker uses the classic image store.** The default one of Docker 29 compresses each layer and keeps a second copy, for images that never leave the runner. `infra/scripts/preview-images.sh store` changes it, on GitHub's own runners only.
- **A cache of layers would help little.** It empties whenever `backend/uv.lock` changes, which about one commit in five does, and the layer still has to be downloaded and unpacked.

## 4. Releases

- Implemented in `.github/workflows/deploy.yml`: every merge builds the api, worker, web and admin console images once (amd64 + arm64) and deploys them by digest, as one release of the `horizon` chart, to `sandbox` ([hosting substrates](../01-architecture/13-hosting-substrates-and-sandbox.md)), then, once the `HORIZON_AWS_DELIVERY` repository variable is `enabled`, to `dev` and `staging`; a `v*` tag pushed by a maintainer promotes the same digests to `production`. Each step runs the deployment gate ([work management §5](work-management.md#5-dependencies-and-completion-evidence)), the migration Job, an atomic `helm upgrade` of every role, and smoke checks of each role ([infrastructure §5](../01-architecture/11-infrastructure.md#5-infrastructure-as-code-and-delivery)).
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
| `uv sync --project backend --all-groups --locked` | `make setup` | Backend dependencies from `backend/uv.lock`; web dependencies too, once the pnpm workspace has a package. `make setup` also offers, once, to [run your CI checks on your PC](../04-operations/self-hosted-runner.md) |
| `uv run --project backend tools/check.py --changed` | `make check-changed` | Before a push: the areas the branch changes, and only the backend unit tests those changes touch, and the tests that compare the whole project with a list. A changed API contract is compared with the one where the branch left `main` |
| `uv run --project backend tools/check.py [area]` | `make check [AREA=…]` | Every check, or one area: backend, tools, web, infra, docs, agent |
| — | `make test` · `make lint` · `make fmt` | Backend and tools tests · lint, format check, types and module boundaries · format and safe fixes |
| `uv run --project backend python tools/new_module.py <name>` | `make module NAME=<name>` | New backend module from the template ([repository structure §2](repository-structure.md#2-module-layout-backend)) |
| `uv run --project backend uvicorn horizon.entrypoints.api:app --reload --app-dir backend/src` | `make api` | FastAPI with reload |
| `uv run --project backend uvicorn horizon_gateway.app:app --port 8001 --app-dir backend/src` | — | The ingestion gateway, as `ingest_rt`; it accepts agents once `HORIZON_GATEWAY_AGENT_CA` holds an agent CA, and enrols them once `HORIZON_GATEWAY_AGENT_CA_KEY` holds its key. A Bridge Agent reaches it through `apps/bridge-agent/tools/devedge` ([apps/bridge-agent](../../apps/bridge-agent/README.md)) |
| `uv run --project backend uvicorn horizon_console.app:app --port 8002 --app-dir backend/src` | — | The internal admin console's service, as `console_rt`. It accepts tokens of the local realm `horizon-platform` only, which `make up` imports |
| `pnpm --filter @horizon/console dev` | — | The console's app on `127.0.0.1:5174`; proxies `/console/*` to that service ([apps/console](../../apps/console/README.md), with how to make a platform admin) |
| `uv run --project backend uvicorn horizon_portal.app:app --port 8003 --app-dir backend/src` | — | The supplier portal's service, as `supplier_rt`. It accepts tokens of the local realm `horizon-suppliers` only |
| `pnpm --filter @horizon/portal dev` | — | The portal's app on `127.0.0.1:5175`; proxies `/portal/*` to that service ([apps/portal](../../apps/portal/README.md), with how to make a person and a forecast) |
| `uv run --project backend python -m horizon.entrypoints.scheduler` | `make scheduler` | Starts tenants' scheduled runs when they fall due ([ADR-0020](../02-adr/0020-scheduled-tenant-starts.md)); needs the stack (`make up`) and a worker (`make worker`) to run them |
| `uv run --project backend python -m horizon.entrypoints.provisioner` | `make provisioner` | Creates the tenants that the admin console asked for, as `provision_rt` ([runbook](../04-operations/provisioner.md)); needs PostgreSQL and Keycloak. For the tenant's ClickHouse users also `make migrate`, `make scheduler` and the worker of the queue `horizon-billing` |
| `uv run --project backend python -m horizon.entrypoints.openapi`, then `pnpm --filter @horizon/api-client-ts run generate` | `make openapi` | Regenerate `api/openapi.yaml` and the TypeScript client's types |
| `uv run --project backend python -m horizon_console.openapi`, then `pnpm --filter @horizon/console run generate` | `make openapi` | The same for the admin console: `api/console.openapi.yaml` and its app's types |
| `uv run --project backend python -m horizon_portal.openapi`, then `pnpm --filter @horizon/portal run generate` | `make openapi` | The same for the supplier portal: `api/portal.openapi.yaml` and its app's types |
| `pnpm --filter @horizon/web dev` | `make web` | Web app dev server on `127.0.0.1:5173`; proxies `/api/*` to the API ([apps/web](../../apps/web/README.md)). It signs in at the local Keycloak ([how to make a user](../../apps/web/README.md#signing-in-locally)). To work without it, start the API with `HORIZON_DEV_TENANT=<tenant id>` (a tenant made with `python -m horizon.entrypoints.admin`) to act as that tenant, with the roles of `HORIZON_DEV_ROLES` (default `planning-admin`); local only ([security §4.1](../01-architecture/08-multi-tenancy-and-security.md#41-where-the-tenant-context-comes-from)) |

`tools/check.py` is the one check command for people, agents and CI parity. Before a push, `--changed` is enough: it takes about a minute, and `ci` runs every check on the pull request, which merges only when all are green. It leaves to `ci` the tests that a change reaches only through other modules, and those marked `slow` (about 5 seconds or more) unless the branch changes their file. An error only they find then shows on the pull request and not before the push. When the branch changes `api/openapi.yaml`, it also runs the comparison of `ci` for breaking changes, and says how to move the version when it has to. That needs Docker: while it is not running, the check is reported as skipped and `ci` runs it. Open the pull request as a draft once the code is done: `ci` runs on drafts, and `merge-when-ready` leaves them alone until they are ready. On the PC, run the integration test files that the change touches, by name, and leave the whole suites to `ci`. A change of a migration, of sign-in or of tenant isolation runs the tests of that part here before the pull request opens. Run everything for a change that reaches far, or while the repository is private and a failed run costs minutes. It runs ruff, the formatter check, mypy, the import-linter contracts and pytest for the backend, the `tools/` tests (workbot, `check.py`, repository layout), each web package's `lint`, `typecheck` and `test` scripts, `terraform fmt`, the compose file validation and the link check, and prints only what fails. A tool that isn't installed locally (terraform, docker, lychee, pnpm, go, golangci-lint) is reported as skipped, and so is an area with nothing to check yet; CI always runs them. Each new area adds its checks there; the Go Bridge Agent's are `go vet`, `go test` and golangci-lint.

**Tests that compare the whole project with a list** have the mark `whole`: every table is known to retention, every error code is in the API design, every queue has a worker. A new table, column, queue or dataset column fails them without touching their files, so `--changed` runs all of them for any backend change. Give the mark to a new test of this kind. Those of the database need `postgres`, `clickhouse`, `minio` and `temporal`; while these are not up, the check is reported as skipped, with the command that starts them.

**Several branches at once.** Memory is what runs out first. On 2026-12-28 a PC with 16 GB had 0.9 GB left with the whole stack and four branches in work, each with its agent. Two at a time is what such a PC holds. Start only the services a test needs, `make up SERVICES="postgres clickhouse"`, and stop them when no other branch uses them. `tools/worktrees.py` lists the worktrees whose pull request was merged, says why each other one stays, and removes the first with `--remove`; it never removes one with a change, a commit or a local file that is nowhere else.

Workspaces: Python uses one uv workspace rooted in `backend/` (`backend/pyproject.toml`, `backend/uv.lock`). TypeScript uses the root pnpm workspace (`pnpm-workspace.yaml`: `apps/*`, `packages/*`). Optional pre-commit hooks are described in [CONTRIBUTING](../../CONTRIBUTING.md#optional-pre-commit).

### Local stack

`infra/docker/compose.yaml` runs every backing service of the [platform contract](../01-architecture/13-hosting-substrates-and-sandbox.md#3-platform-contract), with the versions the sandbox data services use. It needs Docker with Compose v2.

| Without make | With make | Does |
|---|---|---|
| `docker compose -f infra/docker/compose.yaml up -d --wait` | `make up` | Start the stack; returns once every service is healthy (about 80 s cold, 50 s warm) |
| `docker compose -f infra/docker/compose.yaml up -d --wait postgres clickhouse` | `make up SERVICES="postgres clickhouse"` | Start only the services named. `make` also sets up what they hold: the database roles, the lake or the Keycloak secret |
| `docker compose -f infra/docker/compose.yaml down` | `make down` | Stop the stack and keep its data |
| `docker compose -f infra/docker/compose.yaml down -v --remove-orphans` | `make reset` | Stop the stack and wipe its volumes |
| `uv run --directory backend alembic upgrade head`, then `python -m horizon.entrypoints.clickhouse_migrate` | `make migrate` | Apply the PostgreSQL migrations ([backend/migrations](../../backend/migrations/README.md)) and the ClickHouse ones (`horizon/core/clickhouse_sql`); run it after `make up` and after pulling new migrations. Tenants created before ClickHouse get their users with `python -m horizon.entrypoints.admin clickhouse-identities --tenant <id>` |
| `uv run --directory backend python -m horizon.entrypoints.admin create-tenant --slug acme --name "Acme Foods"` | | Create a tenant; the admin interface until authentication exists. It also makes the tenant's encryption key and enrols the tenant in the daily usage job |
| `uv run --directory backend python -m horizon.entrypoints.admin set-plan --tenant <id> --plan essencial` | | Put a tenant on a plan (`--active-series-limit N` for a negotiated limit, `--planner-seats-limit N` where extra seats were sold). `billing-enroll --tenant <id>` enrols a tenant made before the daily usage job |
| `uv run --directory backend python -m horizon.entrypoints.admin set-billing-terms --tenant <id> --first-month 2027-01` | | Start invoicing a tenant (`--payment-days N`, and prices agreed with it: `--negotiated-plan`, `--monthly-fee`, `--extra-block-price`, `--extra-seat-price`). `invoice-final --tenant <id> --last-month 2027-06` makes the last invoice of a customer who leaves (needs Temporal and the grant key) |
| `uv run --directory backend python -m horizon.entrypoints.admin set-member-roles --tenant <id> --user <id> --role viewer` | | Give a member of a tenant exactly these roles (repeat `--role`) and end their sessions; the change is audited. Refused for the tenant's last tenant admin |
| `uv run --directory backend python -m horizon.entrypoints.admin projection-redrive --tenant <id> --run <id>` | | Load a completed run's ClickHouse projections once more after a failed load (needs Temporal and the grant key). `projection-retention-enroll --tenant <id>` enrols a tenant made before the weekly retention passes; `retention-preview --tenant <id>` lists the runs and frozen plans that they would delete, and deletes nothing. |
| `uv run --directory backend python -m horizon.entrypoints.admin outbox-redrive --tenant <id>` | | Deliver a tenant's parked outbox events again once their cause is fixed (`--topic <topic>` for one topic); audited. `outbox-parked --tenant <id>` prints how many are parked |
| `uv run --project backend python -m horizon.entrypoints.worker --task-queue horizon-billing` | | The worker of the daily usage job, which the scheduler starts at 03:00 UTC |
| `uv run --project backend python -m horizon.entrypoints.worker --task-queue horizon-identity` | | The identity worker: it makes the member changes and sends the invitations that the API is asked for ([ADR-0023](../02-adr/0023-identity-worker.md)). Mail arrives in Mailpit, `http://127.0.0.1:8025` |
| `uv run --project backend python -m horizon.entrypoints.worker --task-queue horizon-notifications` | | The notifications worker: it mails users that their forecast runs ended ([security §9.1](../01-architecture/08-multi-tenancy-and-security.md#91-notifications)), also to Mailpit. The default worker dispatches the events and the scheduler starts the mail, so both must run |
| `uv run --project backend python -m horizon.entrypoints.worker --task-queue horizon-webhooks` | | The webhooks worker: it sends events to customers' URLs ([security §9.2](../01-architecture/08-multi-tenancy-and-security.md#92-webhooks)). It refuses local addresses here too, so an endpoint on this machine gets nothing; its tests have a server of their own. The default worker and the scheduler must run |

Ports bind to `127.0.0.1` only, and the backend's defaults use `127.0.0.1` rather than `localhost`, which can try IPv6 first and stall. The one exception is the address of the realm `horizon-platform`, `http://localhost:8080`: browsers take no security key from a page at an IP address. The console still reads its keys from `127.0.0.1`. Credentials are local-only defaults for synthetic data (PostgreSQL: the administrator `horizon` / `horizon`, which only bootstraps the roles, and one role per process, `api_rt`, `worker_rt`, `ingest_rt` for the ingestion gateway, and `horizon_owner` for migrations, each with the password `<role>-local`, created by `make up`; MinIO: root `horizon` / `horizon-local` for setup only, and one user per runtime, `horizon-api`, `horizon-worker` and `horizon-gateway`, each with the password `<user>-local`, which `make up` creates with the lake bucket; ClickHouse: the administrator `horizon` / `horizon`, which only the `admin` role's settings get, for migrations and tenant users; each tenant's users have passwords derived from the local key; Keycloak and Grafana admin `admin` / `admin`), and each can be overridden from the environment (`HORIZON_PG_PASSWORD`, `HORIZON_CH_PASSWORD`, `HORIZON_KC_ADMIN_PASSWORD` …). Keycloak keeps its data in a `keycloak` database on the same PostgreSQL, as in sandbox. It imports the realm `horizon` from `infra/keycloak/horizon-realm.json` when the realm does not exist, and keeps an existing one: after changing the file, delete the realm (admin console, or `make reset`) and restart `keycloak`. The realm has no users; the integration tests create synthetic tenants and users through the admin API. Keycloak sends its mail (password reset, e-mail verification) to Mailpit, whose web UI shows it. `make up` creates the lake bucket `horizon-lake-local` (`tools/lake_local.py`): versioned, encrypted at rest, no anonymous access, the lifecycle of `infra/lake/retention.json`, and each runtime limited to its prefixes by `infra/lake/policies/`. The init script that creates the `keycloak` database runs only on a fresh `postgres` volume: if the stack was first started without it, run `make reset`.

Memory: the limit is the most a service may use. Idle use was measured with `docker stats` right after `make up`, on Docker Desktop (Windows 11, x86_64, a 4-CPU and 6 GB VM).

| Service | Image | Endpoints | Limit | Idle |
|---|---|---|---|---|
| `postgres` | `postgres:16.16` | `localhost:5432`, databases `horizon` and `keycloak` | 512 MiB | 81 MiB |
| `clickhouse` | `clickhouse/clickhouse-server:26.8.61.11` | HTTP `localhost:8123`, native `localhost:9000` | 2 GiB | 129 MiB |
| `valkey` | `valkey/valkey:9.2.2-alpine` | `localhost:6379` (cache only, no persistence) | 256 MiB | 11 MiB |
| `minio` | `cgr.dev/chainguard/minio` (MinIO `RELEASE.2026-12-07T00-10-36Z`) | S3 API `http://localhost:9900`, console `http://localhost:9901` | 512 MiB | 63 MiB |
| `temporal` | `temporalio/temporal:1.10.2` (dev server, Temporal Server 1.32.3, `TenantId` search attribute registered) | gRPC `localhost:7233`, UI `http://localhost:8233`; `make worker` runs a worker against it | 512 MiB | 70 MiB |
| `keycloak` | `quay.io/keycloak/keycloak:26.8.2` | `http://localhost:8080` | 1 GiB | 576 MiB |
| `mailpit` | `axllent/mailpit:v1.34.1` | SMTP `localhost:1025`, UI `http://localhost:8025` | 128 MiB | 12 MiB |
| `lgtm` | `grafana/otel-lgtm:0.42.0` (OpenTelemetry collector, Loki, Grafana, Tempo, Prometheus) | Grafana `http://localhost:3000`, OTLP gRPC `localhost:4317`, OTLP HTTP `http://localhost:4318` | 1 GiB | 760 MiB |
| **Total** | | | **5.9 GiB** | **1.7 GiB** |

The stack therefore runs on a 16 GB laptop with room for the API, an IDE and a browser. On Docker Desktop, give the VM at least 6 GB. `tools/tests/test_local_stack.py` keeps this table, the limits (at most 6 GiB in total) and the pinned versions in step with the compose file.

**Changing a version.** Images are pinned by tag and multi-arch digest; change both together (`docker buildx imagetools inspect <image>:<tag>` prints the digest). The compose file is the source of truth: the sandbox data services ([#91](https://github.com/VoryxalSoftworks/project-horizon/issues/91)) and the CI service containers of the `integration` job in `.github/workflows/ci.yml` must use the same versions. The test compares every image they reference with this file. A CI image pinned by digest must match both tag and digest, so bump `ci.yml` in the same PR. The sandbox values don't exist yet. MinIO no longer publishes images upstream, so the stack uses Chainguard's build. Its free tier has floating tags only, so the digest is the pin and a hand-maintained `horizon.version` label records the MinIO release. When bumping, or when an old digest can no longer be pulled, re-pin to the current `latest-dev` digest and set the label from `docker run --rm cgr.dev/chainguard/minio:latest-dev@<digest> --version`. The Temporal dev server's `horizon.temporal-server` label records the server version it embeds; sandbox's `temporalio/server` tag must equal it.

### Backend settings, logs and probes

Every backend process reads its configuration from `HORIZON_*` environment variables (`horizon.core.settings`) and checks it at startup: an invalid value stops the process with an error that names the variable but never shows its value. In the local environments (`HORIZON_ENVIRONMENT` set to `local`, the default, `ci`, or `preview`, the throwaway CI cluster), the connection settings default to the local stack, using the same variables as `compose.yaml` (`HORIZON_PG_USER`, `HORIZON_PG_PASSWORD`); the lake credentials default to the process's own MinIO user (`HORIZON_S3_ACCESS_KEY` and `HORIZON_S3_SECRET_KEY` override them). Deployed environments never fall back to them. A dependency whose settings are not set there (`HORIZON_PG_HOST`, `HORIZON_PG_USER` and `HORIZON_PG_PASSWORD` together; `HORIZON_CACHE_URL`; `HORIZON_S3_BUCKET`) is "not configured", and a partly configured database stops startup. Locally, each process connects to PostgreSQL as its own role (`horizon.core.db_roles`): the API as `api_rt`, the worker as `worker_rt`, the ingestion gateway as `ingest_rt`, the migrations as `horizon_owner`; `HORIZON_PG_USER` and `HORIZON_PG_PASSWORD` override that. Deployed, each pod mounts its own role's secret.

Secrets reach a deployed pod as a Kubernetes Secret, synced by External Secrets on every substrate. The pod reads them as environment variables, or as files in the directory `HORIZON_SECRETS_DIR` names, one file per variable (`HORIZON_PG_PASSWORD`, ...). An environment variable wins over a file, and a `HORIZON_SECRETS_DIR` that is not a directory stops startup.

| Setting | Local default | Deployed |
|---|---|---|
| `HORIZON_KEY_SERVICE` (envelope encryption, `horizon.core.platform.key_service`) | `local`: AES-256-GCM with `HORIZON_LOCAL_KEY`, a fixed development key | `aws-kms` (region `HORIZON_KMS_REGION`), or unset (not configured). `local` is refused. The OCI Vault adapter is [#166](https://github.com/VoryxalSoftworks/project-horizon/issues/166) |
| `HORIZON_OTLP_ENDPOINT` (OTLP/HTTP base URL for traces, metrics and logs, `horizon.core.telemetry`) | `http://127.0.0.1:4318`, the `lgtm` service, in `local` only; `ci` and `preview` export nothing. An empty value turns export off | The OpenTelemetry collector, once infra sets it ([#7](https://github.com/VoryxalSoftworks/project-horizon/issues/7)); unset, nothing is exported. Other standard `OTEL_EXPORTER_OTLP_*` variables, such as headers, still apply |
| `HORIZON_LIMITS_SERIES_PER_RUN`, `_RUN_CONCURRENCY`, `_TENANTS`, `_UPLOAD_MB` | 200 000, 1, 10, 50 | Required by the API and the scheduler: the chart renders them from `api.limits` in `infra/environments/<env>/api.values.yaml`, and neither starts without each one. Roles that enforce no cap (the migration job) don't need them |
| `HORIZON_TEMPORAL_ADDRESS`, `HORIZON_TEMPORAL_NAMESPACE`; `HORIZON_TEMPORAL_TLS_CERT` and `_KEY` (PEM, both or neither) | `127.0.0.1:7233`, `default`, no TLS (the Compose dev server) | `sandbox`: the in-cluster server, namespace `horizon-sandbox`, no TLS. `dev`, `staging`, `production`: Temporal Cloud `<namespace>.<account>.tmprl.cloud:7233` with mTLS, the certificate and key mounted from External Secrets. `dev`, `staging` and `production` refuse to start without the certificate and key, which are read at start: a rotated certificate takes effect when the pods restart. Unset: not configured, and the worker refuses to start. Every namespace registers the `TenantId` search attribute (Keyword): Compose does it locally, #91 on sandbox, #94 on Temporal Cloud |

Provider SDKs (`boto3`, `botocore`, `oci`) are imported only in `horizon.core.platform`; the `lint-imports` contract "Provider SDKs only in horizon.core.platform" fails CI otherwise.

Logs are one JSON object per line on stdout, uvicorn's included. Each line carries `request_id` and `trace_id`, and `tenant_id` inside a tenant context. A valid inbound `X-Request-ID` is kept and echoed in the response, otherwise one is generated. The trace id is the active OpenTelemetry span's, which continues a W3C `traceparent` header when there is one. Each request writes one `request` line with its method, route template, status and duration.

**Telemetry.** Every process uses the OpenTelemetry SDK (`horizon.core.telemetry`): server spans and HTTP metrics for FastAPI, database spans for asyncpg (statement text, never its parameters) and client spans for httpx. Every span started inside a tenant context carries `tenant.id`. Traces, metrics and logs go over OTLP/HTTP to `HORIZON_OTLP_ENDPOINT`, the same contract as every environment. Locally, after `make up`, open Grafana at `http://localhost:3000` (`admin` / `admin`) and use Explore: Tempo for traces (service `horizon-api`), Loki for logs and Prometheus for metrics. Metrics arrive once a minute. Tests export nothing and read spans in memory.

`/healthz` answers while the process is up. `/readyz` checks PostgreSQL, Valkey and the `HORIZON_S3_BUCKET` bucket (default `horizon-lake-local`) at once, and answers 503 naming the checks that failed or timed out. Three placeholder answers keep an environment that lacks a dependency deployable; each still answers 200:

| Answer | When |
|---|---|
| `bucket_missing` | Local environments: the object store answers, but nothing has created the bucket yet. Deployed, a missing bucket is a 503. |
| `unavailable` | `preview` only: the kind cluster runs the API alone, so a dependency that fails or times out is expected. In `local` and `ci` it is a 503. |
| `not_configured` | Deployed environments whose infra does not set that dependency's settings yet. Once they are set, the check is real. |

Integration tests (`@pytest.mark.integration`) use the running local stack and are left out of the default run. Run them after `make up`: `uv run --directory backend pytest -m integration`.

The CI `integration` job runs the same tests against service containers that copy `compose.yaml`: the same images (tag and digest), credentials, commands and host ports. The settings therefore fall back to the same local defaults, with nothing set for CI. `tools/tests/test_local_stack.py` fails when the two drift, so a version bump in `compose.yaml` must change `ci.yml` in the same PR. It runs in five parts (`pytest --part 1/5`), of about 6 minutes each, and up to 9 on a slow runner. The limit of 15 minutes is there for a hang. The parts take about the same time: `backend/tests/integration_times.json` has the seconds of the slow test files, a new slow file says its own time in a line `# ci: about 60 s`, which counts until the table has the file, and any other counts as a short one. When a file takes much longer than its entry, the part ends with a warning on the pull request's checks, and `uv run --project backend tools/integration_times.py <run ids>` writes the table again from runs of `ci`; give it three or more, as one runner can take nearly twice as long as another. A file runs on one processor, so divide one that takes more than 4 minutes. Within a part, as in `backend`, `pytest -n` runs one process per processor (four at most), whole files at a time (`--dist loadfile`). Every test makes its own databases, tenants and lake prefixes, and every process its own Temporal namespace, so tests must not count on being alone on the stack, clean up only what they made, and compare no answer that changes when a service is slow: a set-up that every process shares goes through `_first_to_set_up` in `backend/tests/conftest.py`. The `coverage` job combines their coverage with that of the unit tests, which run in `backend`, and posts it as one PR comment, updated on every push. A fork PR gets only the job summary.

### Synthetic data

`make seed` (or `uv run --project backend python -m horizon.synthetic`, `--help` for every option) writes a deterministic dataset to `data/synthetic/`. The generator (`backend/src/horizon/synthetic/`) produces realistic demand (trend, yearly seasonality, Brazilian national holidays, Black Friday and year-end peaks, promotions, smooth, erratic, intermittent and lumpy series, stockouts of an item at a location with the matching inventory) so the whole stack, including forecasting, can be exercised on a laptop. It reads no input and uses no network. Its libraries (`numpy`, `pyarrow`) are in the backend's `synthetic` dependency group, part of `dev`, so the API image does not ship them; production code never imports the package (a test checks it).

| Profile | Series × history | Time | Disk |
|---|---|---|---|
| `tiny` | 200 × 2 years | < 1 s | ~3 MB |
| `sample` | 500 × 3 years | ~3 s | ~13 MB |
| `default` | 20 000 × 3 years | ~9 s | ~630 MB |
| `large` | 200 000 × 3 years | ~100 s | ~6.3 GB |

Measured on a laptop (Windows, Python 3.14). Memory stays around 50 to 60 MB at any size: series are generated in chunks and streamed to disk. `--series`, `--years`, `--bucket week|month` and `--seed` override a profile, and `--until <Monday>` moves the end of the history from its fixed date (30 November 2026); sizes are capped at 200 000 series and 10 years.

| Output | What it holds |
|---|---|
| `canonical/` | The upload format, CSV and Parquet: `items`, `locations`, `customers`, `channels`, `hierarchy_levels`, `hierarchy_nodes` (product hierarchy with 8 levels, location 4, customer 3, channel 2) and `demand_history` at item × location × customer × channel × period. A missing period has no row; `observation_state` is `observed` (recorded zeros included) or `censored` ([domain model §4.1](../01-architecture/01-domain-model.md#41-grain-and-observation-states)). Provisional until the canonical data model item fixes the format. |
| `canonical/inventory_snapshot` | Opening stock balance of every active item × location in every period (CSV and Parquet): `on_hand`, `in_transit`, `allocated`, `blocked` ([domain model §2.2](../01-architecture/01-domain-model.md)). A stockout belongs to the item at the location: every customer and channel of the pair is censored in the same periods, and `on_hand` is 0 exactly then, so the stockout rule of [forecasting engine §4](../01-architecture/04-forecasting-engine.md#4-cleansing) can be tested. Provisional like the other canonical files |
| `erp/` | A Protheus-style extract, one CSV per entity (`SB1`, `SM0`, `SA1`, `SD2`, `SB2`): missing periods have no row, recorded zeros have a zero row, stockout periods carry the censored quantity, `SB2` holds one stock balance per branch, product and period |
| `truth/truth.parquet` | Every series-period with its true demand, state (`inactive`, `observed`, `recorded_zero`, `missing`, `censored`), demand class, promotion and holiday flags: the answer key for data quality and forecasting tests |
| `manifest.json` | Profile, seed, grain, row counts and a SHA-256 per file. Written last: a directory without it is incomplete |

The ERP extract maps to the canonical files as follows. The upload workflow ([#16](https://github.com/VoryxalSoftworks/project-horizon/issues/16)) can test its mapping against it:

| ERP file · column | Canonical file · column | Note |
|---|---|---|
| `SB1` · `B1_COD`, `B1_DESC`, `B1_UM`, `B1_PRV1` | `items` · `item_code`, `description`, `uom`, `unit_price` | |
| `SB1` · `B1_GRUPO` | `items` · `product_line_code` | Only the lowest product level; the upper levels are not in the ERP |
| `SM0` · `M0_CODFIL`, `M0_FILIAL` | `locations` · `location_code`, `name` | `M0_CIDENT`, `M0_ESTENT`: city and state names |
| `SA1` · `A1_COD`, `A1_NOME` | `customers` · `customer_code`, `name` | `A1_LOJA` is always `01`; `A1_SATIV1` is the segment |
| `SD2` · `D2_FILIAL`, `D2_COD`, `D2_CLIENTE`, `D2_XCANAL` | `demand_history` · `location_code`, `item_code`, `customer_code`, `channel_code` | `D2_XCANAL` is a custom field: Protheus has no standard channel column |
| `SD2` · `D2_EMISSAO` | `demand_history` · `period_start` | `YYYYMMDD` text, the start of the period |
| `SD2` · `D2_QUANT`, `D2_TOTAL` | `demand_history` · `quantity`, `value` | A period with no `SD2` row is `missing`, not zero |
| `SB2` · `B2_FILIAL`, `B2_COD`, `B2_XDATA` | `inventory_snapshot` · `location_code`, `item_code`, `snapshot_date` | `B2_LOCAL` is always `01`. `SB2` holds the current balance only, so a history is one extract per period; `B2_XDATA` (custom) dates it |
| `SB2` · `B2_QATU`, `B2_SALPEDI`, `B2_RESERVA`, `B2_XBLOQ` | `inventory_snapshot` · `on_hand`, `in_transit`, `allocated`, `blocked` | `B2_XBLOQ` is a custom field for stock on quality hold |

The same profile and seed give byte-identical files; the chunk size changes memory use, not the output. A non-empty output directory is refused unless `--overwrite` (which `make seed` passes), and even then only if the generator created it (it holds a `.horizon-synthetic` marker); only the generator's own files are replaced, and sub-directories that are symbolic links are refused.

### Benchmarks

Every model change is measured on the same datasets with the same metrics ([testing strategy §5](testing-strategy.md#5-ml-evaluation-gates)). `make bench` (or `uv run --project backend python -m horizon.benchmarks run synthetic-default`) scores every registered model on one dataset of the manifest and writes the result. The harness (`backend/src/horizon/benchmarks/`) is a development tool like the generator; the metrics and models it scores live in `horizon.ml`. Their libraries (`numpy`, `polars`) are in the backend's `ml` dependency group, part of `dev`, so the API image does not ship them:

```bash
make bench                          # synthetic-default: 20 000 series, about 12 s and 630 MB the first time
make bench DATASET=synthetic-tiny   # the CI sample: 200 series, about 1 s
uv run --project backend python -m horizon.benchmarks run m5-ca1-weekly --chosen   # also what a run would publish
uv run --project backend python -m horizon.benchmarks compare <base.json> <head.json>
```

`--chosen` adds the forecast a run would publish: the models chosen per series and their calibrated interval, from four rolling origins before the test window ([forecasting engine §7 and §9](../01-architecture/04-forecasting-engine.md#7-model-selection-and-ensembling)). It costs five times the models, about 5 min for `m5-ca1-weekly`, and prints the coverage by demand class and lag with the periods of each, and that of the ranges of groups of series by level. `m5-weekly`, the ten stores, is what judges the levels: about 45 min on one process.

A pretrained model is scored from a local copy of its pinned weights, which is checked before it loads. The copy is fetched once from its source at the pinned revision (`horizon.ml.foundation`), and the same copy is what the operator publishes to the lake for runs:

```bash
uv run --project backend hf download amazon/chronos-bolt-small --revision 772f3d25d38aec6d914c8949dab4462e2d46f5d8 \
    --include "*.json" "*.safetensors" --local-dir <directory>
uv run --project backend python -m horizon.benchmarks run m5-ca1-weekly --pretrained chronos_bolt_small=<directory>
uv run --project backend python -m horizon.entrypoints.admin publish-weights chronos_bolt_small --from <directory>
```

**The planning grid** has a benchmark of its own: `uv run --project backend python -m horizon.benchmarks grid` times `grid:query` on 200,000 series × 52 weeks, for a plan without edits and one with many, one request at a time, through the API and in throwaway databases on the local stack. It prints p50 and p95 per kind of query, the machine, and how busy it was, and exits with 1 when a p95 is over 300 ms or a metric query takes 10 s. It also times `grid:ranges` on the same rows, which has no target, and `metrics:query` on the plan with many edits, which has 10 s: the limit of ClickHouse for a tenant's reader. `--millions 2 --repeats 5` times only those, on 2 million series, and needs about 8 GB of free memory. Close everything else first: a busy machine measures itself. It needs PostgreSQL, ClickHouse and Valkey from the stack.

| Piece | Where |
|---|---|
| Datasets manifest | [`benchmarks/datasets.toml`](../../benchmarks/datasets.toml): source, frozen split (`test_start`, `horizon`, `season_length`) and a SHA-256 of every file the harness reads, per dataset. Data is never in git: synthetic datasets are regenerated from profile and seed; public datasets live in object storage, downloaded once and checked against the same SHA-256 ([benchmarks/README.md](../../benchmarks/README.md#public-datasets)) |
| Metrics | `horizon.ml.metrics`: value-weighted WAPE, bias, MASE, pinball loss, 80 % interval coverage, plus absolute error and the share of periods forecast above zero for scopes without demand ([forecasting engine §6](../01-architecture/04-forecasting-engine.md#6-backtesting)) |
| Models | `horizon.benchmarks.runner.MODELS`: seasonal naive (`horizon.ml.baselines`), the floor every model must beat, and every challenger a forecast run computes (`horizon.ml.challengers`), the pretrained one only with `--pretrained`. `run --every-model` adds the models no run computes yet (AutoARIMA) |
| Results | `data/benchmarks/results/<dataset>/<commit>.json` (`-dirty` with uncommitted changes), git-ignored: metrics per model, run time, commit, `uv.lock` hash, dataset and manifest-entry hashes, seed and host |

`compare` prints every metric of two results of the same dataset and split with its relative change (and a note when they come from different machines, whose run times are not comparable), and marks WAPE or pinball loss worse by more than 1 % and coverage outside 75–85 %, the thresholds of the release gate. It reports and does not block. The CI sample runs on every pull request as a backend test, twice, to check that the same input gives identical metrics. If the generator's output changes, the pinned SHA-256 no longer matches and the run stops: update the manifest in the same pull request, with the reason. The panel is the demand as uploaded, over every period from the first to the last: recorded quantities, missing periods as zero (even a period with no row in any series, so seasonal lags stay aligned) and censored (stockout) periods at their recorded quantity, in training and in the test window alike, with no cleansing ([#24](https://github.com/VoryxalSoftworks/project-horizon/issues/24)) and one holdout window, not rolling origins ([#25](https://github.com/VoryxalSoftworks/project-horizon/issues/25)).
