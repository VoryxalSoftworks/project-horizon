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

The dev server proxies `/api/*` to the local API (`make api`) and drops the prefix, so `/api/healthz` reaches `/healthz`. The target is `http://127.0.0.1:8000`; set `HORIZON_API_URL` to use another one. Deployed environments serve the API on its own origin, so `/api` exists only in development.

## API client

Calls to the API go through `src/api/client.ts`, which uses [`@horizon/api-client-ts`](../../packages/api-client-ts/README.md): the types come from `api/openapi.yaml`, so don't write `fetch` calls by hand.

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
