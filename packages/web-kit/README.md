# @horizon/web-kit

What Horizon's web apps share ([10 Frontend §2](../../docs/01-architecture/10-frontend.md#2-application-structure)): the customers' app, [`apps/web`](../../apps/web/README.md), the internal admin console's, [`apps/console`](../../apps/console/README.md), and the supplier portal's, [`apps/portal`](../../apps/portal/README.md). The apps compile its source, so it has no build of its own. Something belongs here once two apps need it.

| Import | Holds |
|---|---|
| `@horizon/web-kit/design-system` | The components and `cx` |
| `@horizon/web-kit/styles.css` | Tailwind with the tokens: the one stylesheet of each app |
| `@horizon/web-kit/session` | The OIDC session ([10 Frontend §2.1](../../docs/01-architecture/10-frontend.md#21-sign-in-and-route-guards)). Each app makes one, for its client of its realm |
| `@horizon/web-kit/i18n` | Which of an app's languages to use, and the choice of another. Each app has its own catalogues |
| `@horizon/web-kit/lib` | Theme, formats, the reading of API answers and pages, and forms for one action |
| `@horizon/web-kit/forecast` | The table of a forecast that a customer sends to a supplier, with its pages and periods. The supplier reads it in the portal, and the customer looks at it before sending. Only an app that imports it needs its words: `common.loading` and `lines.*` |
| `@horizon/web-kit/testing` | axe-core with the WCAG 2.2 A and AA rules, `focused()`, which waits for the focus, and `fakeProvider()`, a Keycloak behind `fetch` |
| `@horizon/web-kit/testing/totp` | One-time codes for the end-to-end tests. It loads no browser code |
| `@horizon/web-kit/eslint` | The ESLint rules of the apps |

The parts that show words of their own (`Failure`, `MoreButton`, `ActionForm`) take them from the app's catalogue: `common.close`, `common.loading`, `common.more`, `common.retry` and `common.shown`. An app without one of them does not type-check.

| Do | Command |
|---|---|
| Storybook on <http://127.0.0.1:6006> | `pnpm --filter @horizon/web-kit storybook` |
| Storybook into `storybook-static/` | `pnpm --filter @horizon/web-kit build` |
| Tests | `pnpm --filter @horizon/web-kit test` |

## Design system

- **Tokens.** `tokens.css` is the only file with colour values: light on `:root`, dark on `[data-theme="dark"]`. Tailwind maps them to classes such as `bg-surface`, `text-fg` and `border-line`, and its default palette is switched off. A new colour gets a token in both themes; `tokens.test.ts` checks that both themes match and meet WCAG 2.2 AA contrast.
- **Themes.** `src/lib/theme.ts` keeps the user's choice (light, dark or system) in local storage and sets `data-theme` on `<html>`.
- **Components.** Radix primitives with our styling. Each component has a `*.stories.tsx` next to it, and a test fails when one is missing. Strings come in through props, so components hold no text.
- **Accessibility.** `a11y.test.tsx` renders every story in both themes and runs axe-core on it (WCAG 2.2 A and AA rules; contrast is checked on the tokens, since jsdom computes no colours). `eslint-plugin-jsx-a11y` runs with lint. Both run in the CI `web` job.
