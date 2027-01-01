# apps/portal

The web app of the supplier portal, for the people who read forecasts for a customer's supplier ([10 Frontend §2.3](../../docs/01-architecture/10-frontend.md#23-the-supplier-portal), [ADR-0036](../../docs/02-adr/0036-let-suppliers-in-through-a-door-of-their-own.md)). It lists the customers that let the person in, accepts an invitation, and shows the forecast that was sent. It shares the design system and the sign-in session with the other apps through [`packages/web-kit`](../../packages/web-kit/README.md), and holds none of their code. No image has it yet.

| Do | Command, from the repository root |
|---|---|
| The portal's service, on port 8003 | `uv run --project backend uvicorn horizon_portal.app:app --port 8003 --app-dir backend/src` |
| Dev server on <http://127.0.0.1:5175> | `pnpm --filter @horizon/portal dev` |
| Lint, type-check, unit tests | `pnpm --filter @horizon/portal lint`, `typecheck`, `test` |
| Types of the service's contract | `make openapi`, or `uv run --project backend python -m horizon_portal.openapi` and `pnpm --filter @horizon/portal generate` |
| End-to-end test | `pnpm --filter @horizon/portal e2e` |

The dev server sends `/portal/*` to the service; `HORIZON_PORTAL_URL` names another one.

## Signing in locally

It takes the local stack with Keycloak (`make up`, `make migrate`).

1. In Keycloak's admin console (<http://127.0.0.1:8080>, realm `horizon-suppliers`), add a user with an e-mail and a password of at least 12 characters, and copy the user's ID.
2. Make a synthetic customer who invites them and sends them a forecast, from `backend/`: `uv run python tests/migrations/portal_tenant.py make <user ID>`. It prints the tenant's id.
3. Open <http://127.0.0.1:5175> and sign in. The first sign-in sets up the second factor.
4. `uv run python tests/migrations/portal_tenant.py remove <tenant id>` takes all of it away again.

## End-to-end test

`e2e/portal.e2e.ts` goes from the first sign-in to the last page of a forecast, once in each language, and presses no mouse button: Tab has to reach each control. On each page that it goes through it runs axe, with the contrast that the unit tests cannot measure; they run axe on the others too, such as an address that does not exist. It makes the people in the local Keycloak and a tenant in the local database, and deletes both afterwards. It starts the service and the built app itself, so ports 8003 and 5175 must be free. CI runs it in the `preview` job.

| Variable | Value |
|---|---|
| `HORIZON_E2E_CHANNEL` | Optional: an installed browser, such as `msedge` or `chrome`. Without it, first run `pnpm --filter @horizon/portal exec playwright install --only-shell chromium` |
