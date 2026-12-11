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
| Production build into `dist/` | `pnpm --filter @horizon/web build` |

`uv run --project backend tools/check.py web` runs lint, type-check and tests, the same as the CI `web` job, which also builds.

The dev server proxies `/api/*` to the local API (`make api`) and drops the prefix, so `/api/healthz` reaches `/healthz`. The target is `http://127.0.0.1:8000`; set `HORIZON_API_URL` to use another one. Deployed environments serve the API on its own origin, so `/api` exists only in development.
