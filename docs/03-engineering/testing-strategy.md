# Testing Strategy

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-28 |
| **Related** | [Development workflow](development-workflow.md) · [Forecasting engine §14](../01-architecture/04-forecasting-engine.md#14-model-governance) |

---

## 1. Principles

- Test **behaviour at module boundaries** (`api.py` use cases), not private internals.
- Prefer **real dependencies in containers** over mocks for databases and Temporal. Mock only external services we do not control (ERPs, LLM provider, billing), using recorded fixtures.
- Every bug fix comes with a test that fails without the fix.
- ML quality is tested with **statistical gates**, not only unit tests.

## 2. Test pyramid

| Level | Scope | Tools | Runs |
|---|---|---|---|
| Unit | Domain logic, disaggregation maths, metric functions, DSL compiler | pytest, Hypothesis, Vitest, `go test` | Every pull request, < 3 min |
| Integration | Module use cases against PostgreSQL, ClickHouse, S3 (MinIO), Temporal test server | pytest against the local stack (`make up`) and, in CI, service containers with the same images. Each run gets its own Temporal namespace, so two runs can share one stack | Every pull request, < 10 min as a rule |
| Contract | OpenAPI compatibility; connector contracts against recorded fixtures; webhook signatures | Schemathesis, VCR fixtures | Every pull request |
| End-to-end | Critical user journeys in the browser | Playwright | Every pull request that can affect them; later also after each deploy ([#93](https://github.com/VoryxalSoftworks/project-horizon/issues/93)) |
| Performance | Grid latency and propagation **under mixed load** (concurrent forecast loads, ingestion, exports), forecast run throughput | k6, Locust, synthetic tenants | Weekly + before release |
| Security | Cross-tenant suite (API, WebSocket, copilot tools, background jobs, caches, export downloads, webhooks), credential and role checks, authorization matrix, DAST | pytest, OWASP ZAP | Every pull request (cross-tenant), nightly (roles, RLS), weekly (DAST) |
| ML evaluation | Accuracy, calibration, run time | Benchmark harness | Nightly + on engine changes |

**The focus in the web apps** (#622). A screen that moves the focus when something appears does it in `useLayoutEffect`, so both come at once and `toHaveFocus()` can ask right away. `useEffect` runs after the change is drawn: a person who uses the keyboard has the focus nowhere for a moment, and a test on a slow machine fails. ESLint refuses it (`packages/web-kit/eslint.base.js`). Where the focus has to wait, as when a dialog closes, the test waits with `focused()` of `@horizon/web-kit/testing`.

## 3. Property-based tests for planning invariants

The planning engine's invariants ([domain model §6](../01-architecture/01-domain-model.md#6-invariants)) are tested with **Hypothesis**: random hierarchies, random locks, random sequences of adjustments. After every sequence:

- every aggregate equals the sum of its leaves, in every hierarchy;
- locked leaves are unchanged;
- `set_total` scopes hit their target exactly (within rounding rules);
- replaying the event log from scratch gives the same cells as incremental application;
- no leaf becomes negative unless allowed.

## 4. Critical user journeys (E2E)

1. Upload a CSV, map columns, fix a DQ error, commit.
2. Run a forecast; open the accuracy report; drill into one series' explanation.
3. Create a plan version; edit a category total; check that leaves updated; comment; undo.
4. Two users edit overlapping scopes at the same time; both see consistent results.
5. Publish a plan; confirm that snapshots were frozen and the version is read-only.
6. Accept replenishment recommendations; export them.
7. SSO login through a test IdP; access denied outside the user's data scope.

**Implemented: the forecasting workflow through the API** (journeys 1 and 2 without the UI, #152). One driver, `backend/tests/migrations/workflow.py`, takes a synthetic Protheus sales extract through upload, ingestion, snapshot, forecast run, holdout report, export and download, and names the failed step and the run when one fails. It runs twice in CI:
- in the `integration` job, in process against the CI services with the workers of every queue it uses (`test_workflow.py`), in under two minutes;
- in the `preview` job, against the deployed API and worker images with a token from Keycloak ([11-infrastructure §4](../01-architecture/11-infrastructure.md#4-environments)).

**Implemented: the Phase 0 path in a browser** (#87). `apps/web/e2e/phase0.e2e.ts` signs in with a password and a one-time code, uploads the same extract, maps its columns, sees the loaded data, forecasts it, reviews the run and reads the downloaded forecast. It starts the run in the web app (#425), with the shortest horizon the form has, and waits for it to be published. It runs in the `preview` job, after the check above, with the Chromium of the pinned Playwright version. Its rules:
- **It runs against any address.** The environment, the user and the file come from variables ([apps/web/README.md](../../apps/web/README.md#end-to-end-test)); making the tenant and the user is not part of it.
- **It waits for a state, never for a time,** and is not retried: a test that passes the second time hides what failed the first.
- **A failure names the step** and, on a local address only, keeps a trace and a screenshot, which `ci` stores for 7 days as the artefact `browser-test`. They can hold passwords, tokens and data, and the artefacts of a public repository are public, so against any other address the test keeps nothing but the step's name and the error.

**Implemented: a plan changed from Excel** (#143). `apps/web/e2e/excel.ts`, at the end of the Phase 0 path, makes a draft plan, signs in to the add-in's pane through its dialog, reads the plan into a sheet, changes a cell and finds the edit in the web app with its author and reason. Keycloak, the API, the workers and the pane's pages are the real ones. **Excel is not**: a small stand-in (`src/excel/standIn.ts`) takes the place of Office.js. What only Excel can show is a list for a person ([excel-add-in](../04-operations/excel-add-in.md#to-try-in-a-real-excel)).

**Implemented: a platform admin in the internal admin console** (#548). `apps/console/e2e/console.e2e.ts` registers a security key on the first sign-in, is refused with the password alone, signs in with the key, finds a tenant, and changes its plan while a second window is deciding on the same plan. It runs in the `preview` job against its Keycloak and PostgreSQL, through a port-forward to the console's deployed images (#571); from a checkout, it starts the service and the built app itself. The key is Chromium's virtual one: it goes through the browser's own WebAuthn and Keycloak's own pages, and says nothing about the hardware of a physical key, which a person tries.

**Implemented: a supplier's person in the supplier portal** (#611). `apps/portal/e2e/portal.e2e.ts` sets a one-time code up on the first sign-in, is refused with the password alone, accepts a customer's invitation and reads a forecast to its last page, in pt-BR, en and es-419. It presses no mouse button, so a control that Tab does not reach fails it, and it runs axe with contrast on each page it goes through. It runs in the `preview` job against its Keycloak and PostgreSQL. The service and the built app are started from the checkout, since no image has them yet. `backend/tests/migrations/portal_tenant.py` writes the customer and the forecast that was sent: preparing one from a plan is tested with the customer's API.

## 5. ML evaluation gates

- **Benchmark suite:** a fixed set of datasets (anonymised design-partner data with consent, plus public datasets such as an M5 subset), each with a frozen train / test split and stored manifests in `benchmarks/`.
- **Metrics:** value-weighted WAPE, bias, MASE, pinball loss, 80 % interval coverage, run time and core-hours.
- **Gate:** a change to `ml/` cannot be released if any dataset regresses by more than **1 % relative** on WAPE or pinball loss, or coverage leaves the 75 to 85 % band, unless an ADR or written approval from the ML lead accepts the regression with a reason. The coverage of a demand class or a lag is judged from 200 scored periods on, on `m5-ca1-weekly`; on `synthetic-tiny`, which CI runs, it is reported and only the whole is judged, since its classes have too few series. The range of a level of groups of series is judged the same way, on `m5-weekly` ([forecasting engine §9](../01-architecture/04-forecasting-engine.md#9-uncertainty-and-calibration)).
- **Reproducibility check:** the same input and seed must give identical outputs (tolerance 1e-9) across two runs.
- Results are published as a pull-request comment and tracked over time on a dashboard.

## 6. Test data

- Synthetic generator for local development, CI and load tests (configurable size, seasonality, intermittency, promotions, stockouts).
- No production data in tests. Anonymised design-partner data is used only in the benchmark suite and staging, with written consent, and is stored encrypted in a restricted bucket.
