# apps/web

The React + TypeScript web app ([10 Frontend](../../docs/01-architecture/10-frontend.md)), a member of the root pnpm workspace. It is built with Vite, in strict TypeScript, and tested with Vitest and Testing Library.

You need Node 24 or later and pnpm. Corepack ships with Node and installs the pnpm version pinned in the root `package.json` (`corepack enable`, once). From the repository root:

| Do | Command |
|---|---|
| Install | `pnpm install --frozen-lockfile` (or `make setup`) |
| Dev server on <http://127.0.0.1:5173> | `pnpm --filter @horizon/web dev` (or `make web`) |
| Lint (ESLint, then Prettier) | `pnpm --filter @horizon/web lint` |
| Type-check | `pnpm --filter @horizon/web typecheck` |
| Unit tests | `pnpm --filter @horizon/web test` |
| Storybook on <http://127.0.0.1:6006> | `pnpm --filter @horizon/web storybook` |
| Production build into `dist/`, Storybook into `storybook-static/` | `pnpm --filter @horizon/web build` |

`uv run --project backend tools/check.py web` runs lint, type-check and tests, the same as the CI `web` job, which also builds.

The dev server proxies `/api/*` to the local API (`make api`) and drops the prefix, so `/api/healthz` reaches `/healthz`. The target is `http://127.0.0.1:8000`; set `HORIZON_API_URL` to use another one. In a deployed environment the gateway routes `/api` to the API on the same origin.

## End-to-end test

`e2e/phase0.e2e.ts` takes the Phase 0 path in a real browser, from signing in to the downloaded forecast. CI runs it in the `preview` job ([testing strategy §4](../../docs/03-engineering/testing-strategy.md#4-critical-user-journeys-e2e)). `pnpm --filter @horizon/web e2e` runs it against any environment, which these variables name:

| Variable | Value |
|---|---|
| `HORIZON_E2E_URL` | The app's address; `http://127.0.0.1:5173` if not set |
| `HORIZON_E2E_USER`, `HORIZON_E2E_PASSWORD`, `HORIZON_E2E_OTP_SECRET` | A user with the role `planning-admin` in a tenant kept for tests, and the base32 secret of their one-time code |
| `HORIZON_E2E_EXTRACT` | The sales extract to load, as an absolute path: `erp/SD2.csv` of `make seed PROFILE=tiny` |
| `HORIZON_E2E_CHANNEL` | Optional: an installed browser, such as `msedge` or `chrome`. Without it, first run `pnpm --filter @horizon/web exec playwright install --only-shell chromium` |
| `HORIZON_E2E_HOST_RULES` | Optional: Chromium host rules, for an object store whose links name a host this computer cannot resolve |

On the local stack, with the API, the web app and a worker of each queue that `infra/environments/preview/worker.values.yaml` lists running, this makes the user and writes the three sign-in variables to a file (from `backend/tests/core/http`): `uv run --project ../../.. python keycloak_token.py --tenant <id> --roles planning-admin --account-out <file>`. Each run loads the file again and makes a new forecast run.

After a failure, `pnpm --filter @horizon/web exec playwright show-trace <trace.zip>` opens the trace in `test-results/`.

## API client

Calls to the API go through `src/api/client.ts`, which uses [`@horizon/api-client-ts`](../../packages/api-client-ts/README.md): the types come from `api/openapi.yaml`, so don't write `fetch` calls by hand. The client sends the signed-in user's token and refreshes it when needed.

## Developer portal

`/developers` (`src/features/developers/`) is the one page that needs no sign-in. `contract.ts`, a Vite plugin, reads `api/openapi.yaml`: it serves the file at `/openapi.yaml` and gives the page the operations an API key can be given. A route's permission reaches the page through the contract (`x-permission`), so a new operation shows up by itself. A new permission for keys needs its words in the catalogues, and a test fails without them.

## Sign-in and permissions

`src/auth/` signs the user in at Keycloak and keeps the session ([10 Frontend §2.1](../../docs/01-architecture/10-frontend.md#21-sign-in-and-route-guards) has the rules).

- **A route** says who may open it: `staticData: { openTo: "data.read" }`, or `"everyone"` who is signed in. Its entry in `navigation` follows it. `guards.test.tsx` fails for a route that doesn't.
- **An action** the user may not take is hidden with `useCan()` from `src/auth/AuthProvider.tsx`; `useAccount()` gives the user and their tenant. The API enforces every permission on its own.
- **Tests** use `fakeProvider()` (`src/test/provider.ts`), a Keycloak and an API behind `fetch`, and `meFixture()` for the user.

### Signing in locally

Without Keycloak: start the API with `HORIZON_DEV_TENANT=<tenant id>`. The dev server then runs as that tenant, with the roles of `HORIZON_DEV_ROLES`, and there is nothing to sign out of.

With Keycloak, on the local stack (`make up`, `make migrate`), and the API started without `HORIZON_DEV_TENANT`:

1. Create a tenant: `uv run --directory backend python -m horizon.entrypoints.admin create-tenant --slug acme --name "Acme Foods"`.
2. In Keycloak's admin console (<http://127.0.0.1:8080>, realm `horizon`), add a user with an e-mail marked as verified, a first and a last name and a password, and make them a member of the organization `acme`.
3. Give them a role, with the ids of the tenant and of the user: `uv run --directory backend python -m horizon.entrypoints.admin set-member-roles --tenant <id> --user <id> --role planning-admin`.
4. Open <http://127.0.0.1:5173> and sign in. The first sign-in sets up a one-time code in an authenticator app.

To try the production build, write `{"issuer": "http://127.0.0.1:8080/realms/horizon"}` to `dist/config.json` after `vite build`. A deployed environment gets the file from the `web` chart (`web.signIn.issuer`).

## Design system

`src/design-system/` holds the tokens and the shared components ([10 Frontend §2](../../docs/01-architecture/10-frontend.md#2-application-structure)). Screens import from `src/design-system/index.ts`.

- **Tokens.** `tokens.css` is the only file with colour values: light on `:root`, dark on `[data-theme="dark"]`. Tailwind maps them to classes such as `bg-surface`, `text-fg` and `border-line`, and its default palette is switched off. A new colour gets a token in both themes; `tokens.test.ts` checks that both themes match and meet WCAG 2.2 AA contrast.
- **Themes.** `src/app/theme.ts` keeps the user's choice (light, dark or system) in local storage and sets `data-theme` on `<html>`.
- **Components.** Radix primitives with our styling. Each component has a `*.stories.tsx` next to it, and a test fails when one is missing. Strings come in through props, so components hold no text.
- **Accessibility.** `a11y.test.tsx` renders every story in both themes and runs axe-core on it (WCAG 2.2 A and AA rules; contrast is checked on the tokens, since jsdom computes no colours). `eslint-plugin-jsx-a11y` runs with lint. Both run in the CI `web` job.

The shell (`src/app/AppShell.tsx`) has the skip link, header with the language and theme choices, side navigation and `main` landmark. A feature adds its route in `src/app/router.tsx` and its entry in `navigation`.

## Languages and formats

The UI speaks pt-BR (the default), English and Latin American Spanish (es-419), through FormatJS (`react-intl`), as [10 Frontend §5](../../docs/01-architecture/10-frontend.md#5-internationalisation-and-localisation) requires.

- **Messages.** Every string is an ICU message in `src/i18n/pt-BR.json`, `src/i18n/en.json` and `src/i18n/es-419.json`. Components use `<FormattedMessage id="…" />` or `intl.formatMessage({ id })`, never literal text. pt-BR is the reference catalogue: an id that isn't in it doesn't type-check, and `catalogues.test.ts` fails when another catalogue has a missing or extra key or a message that isn't valid ICU. A new string goes into every file.
- **Formats.** Numbers, dates and money go through `useFormat()` from `src/lib/format.ts`: `1.234,56`, `31/12/2026` and `R$ 1.234,56` in pt-BR. Currency is BRL unless the screen names another. In es-419 the formats follow the country in the browser's first Spanish language tag (`formattingLocale` in `src/i18n/locales.ts`): `1,234.56` for `es-MX`, `1.234,56` for `es-AR` and `es-CO`, `31-12-2026` for `es-CL`. Without a country, es-419's own formats apply.
- **Choice.** The header's language select stores the choice in local storage (`horizon.locale`). Without a stored choice, the browser's language decides: any Spanish tag (`es`, `es-MX`, `es-AR`) picks es-419, and an unsupported one falls back to pt-BR. `<html lang>` follows the choice.
