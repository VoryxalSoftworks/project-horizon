# apps/console

The web app of the internal admin console, for the Horizon team only ([10 Frontend §2.2](../../docs/01-architecture/10-frontend.md#22-the-internal-admin-console), [ADR-0031](../../docs/02-adr/0031-platform-admins-and-the-admin-console.md)). It lists the tenants, shows each one's plan, limits and usage, and changes the plan and the limits. It shares the design system and the sign-in session with the customers' app through [`packages/web-kit`](../../packages/web-kit/README.md), and holds none of that app's code.

| Do | Command, from the repository root |
|---|---|
| The console's service, on port 8002 | `uv run --project backend uvicorn horizon_console.app:app --port 8002 --app-dir backend/src` |
| Dev server on <http://127.0.0.1:5174> | `pnpm --filter @horizon/console dev` |
| Lint, type-check, unit tests | `pnpm --filter @horizon/console lint`, `typecheck`, `test` |
| Types of the service's contract | `make openapi`, or `uv run --project backend python -m horizon_console.openapi` and `pnpm --filter @horizon/console generate` |
| End-to-end test | `pnpm --filter @horizon/console e2e` |

The dev server sends `/console/*` to the service; `HORIZON_CONSOLE_URL` names another one.

## Signing in locally

It takes the local stack with Keycloak (`make up`, `make migrate`) and a security key or a passkey, such as Windows Hello or a phone.

1. In Keycloak's admin console (<http://127.0.0.1:8080>, realm `horizon-platform`), add a user with an e-mail, a first and a last name and a password.
2. Under **Role mapping**, assign them the client role `platform-admin` of `horizon-console`.
3. Open <http://127.0.0.1:5174> and sign in. The first sign-in registers the key.

The sign-in pages are at `http://localhost:8080`: browsers refuse a security key on a page at an IP address. A stack that is older than this gets that address with the next `make up`; no realm is deleted for it.

## End-to-end test

`e2e/console.e2e.ts` takes a new platform admin from the first sign-in to a changed plan, with a virtual security key. It makes the account in the local Keycloak and deletes it afterwards, and starts the service and the built app itself, so ports 8002 and 5174 must be free. CI runs it in the `preview` job, against the console's images. How a deployed console is reached is in its [runbook](../../docs/04-operations/admin-console.md).

| Variable | Value |
|---|---|
| `HORIZON_E2E_TENANT` | The slug of a synthetic tenant that exists; `acme` if not set. The test changes its plan |
| `HORIZON_E2E_DEPLOYED` | Optional: any value, when a console is at <http://127.0.0.1:5174> already, such as a port-forward. The test then starts none |
| `HORIZON_E2E_CHANNEL` | Optional: an installed browser, such as `msedge` or `chrome`. Without it, first run `pnpm --filter @horizon/console exec playwright install --only-shell chromium` |

The virtual key goes through the same browser API and Keycloak pages as a physical one. Whether a given key works takes a person who has it.
