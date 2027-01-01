# 10 · Frontend

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-29 |
| **Related** | [Planning engine](05-planning-engine.md) · [API design](09-api-design.md) · [ADR-0003](../02-adr/0003-python-backend-typescript-frontend.md) |

---

## 1. Stack

| Concern | Choice | Why |
|---|---|---|
| Framework | **React 19 + TypeScript (strict)** | Largest hiring pool; mature ecosystem for data-heavy apps |
| Build | **Vite** | Fast dev server and builds; the app is a SPA behind login, so SSR adds little |
| Routing | TanStack Router | Type-safe routes and search params (grid state lives in the URL) |
| Server state | **TanStack Query** | Caching, background refetch, optimistic updates |
| Client state | Zustand (small, local stores) | Only for UI state that is not server state |
| Planning grid | A table of our own on **TanStack Virtual**, to read plans (#30) and to edit them (#432). No AG Grid for now (#31) | It needs a tree, sticky headers and only the visible cells in the page, and a page of rows has at most 200. An edit is one cell, a preview and a confirmation, which no grid has ready made. A paid licence is for range selection, clipboard and fill, and is looked at again with them. |
| Charts | Apache ECharts | Fan charts, large time series, good performance |
| Components | Radix UI primitives + our design system (Tailwind CSS tokens) | Accessible primitives, our own look |
| Forms | React Hook Form + Zod | Schema shared with generated API types |
| i18n | FormatJS (ICU messages) | Plurals, numbers and dates by locale |
| API client | Generated from OpenAPI | Types stay in sync with the backend |
| Testing | Vitest, Testing Library, Playwright | See [testing strategy](../03-engineering/testing-strategy.md) |

## 2. Application structure

```
apps/web/src/
├── app/              # shell, routing, providers
├── auth/             # sign-in, who is signed in
├── excel/            # the add-in for Excel: pages of their own, outside the app and its router
├── features/
│   ├── planning/     # grid, adjustments, comments, locks
│   ├── forecasting/  # runs, accuracy, explanations
│   ├── inventory/    # policies, recommendations, frontier
│   ├── suppliers/    # who they are, who comes in for them, the forecasts sent to them
│   ├── sop/          # cycles, stages, decisions
│   ├── data/         # connectors, imports, DQ reports, mapping wizard
│   ├── copilot/      # side panel
│   ├── notifications/ # the user's own notices, and where they want them
│   ├── developers/   # the developer portal, open without a sign-in
│   └── admin/        # users, roles, SSO, usage, billing
├── lib/              # ws client and what only this app shares
└── i18n/             # pt-BR, en, es-419 message catalogues

apps/console/src/     # the internal admin console's app (§2.2): app, auth, features/{tenants,flags,tenant-requests}, api, i18n

apps/portal/src/      # the supplier portal's app (§2.3): app, auth, features/{customers,forecasts}, api, i18n

packages/web-kit/src/ # what the three apps share
├── design-system/    # tokens, components, their stories
├── session/          # the OIDC session: sign-in, tokens, sign-out
├── i18n/             # which language to use, and the choice of another
├── forecast/         # the table of a forecast for a supplier, the same for who sends it and who reads it
├── lib/              # theme, formats, the reading of API answers and pages, forms for one action
└── testing/          # the accessibility rules, and a Keycloak behind `fetch`
```

Features import shared code from `@horizon/web-kit` and `lib`, never from each other (ESLint boundaries rule). What two apps need is in the package once; what only one needs stays in it.

The first feature screen is the forecast review (`features/forecasting`, #102): `/forecast-runs` lists the runs, and `/forecast-runs/$runId` shows a run's manifest, its error at the decision lag, a series picker and the series' fan chart, with the export. ECharts loads with the first chart, not with the app, and every chart also lists its numbers in a table.

`/forecast-runs/new` (#425) starts a run, for users with `forecast_runs.start`. It offers the newest data of each grain, the first period and how far ahead (3, 6 or 12 months; 12 by default, and at most 6 for daily data, since the API takes 260 periods). `newRun.ts` works out the rest from the length of the history, as [04 §6](04-forecasting-engine.md#6-backtesting) describes for weeks and the same way for days and months. The form shows these values and does not let them be changed: the API accepts a combination that cannot make a run, and the run fails later without a reason (#434). It also offers the newest inventory snapshot that fits the data (#435): one with every key that a run finds balances by (the item, and the location when the data has it) and with a balance before the first period to forecast, within the history. It starts unticked, since a run takes none by default ([04 §4.2](04-forecasting-engine.md#42-stockouts-found-from-inventory)). It says that the run is published by itself when it completes, and which forecast it replaces, and it asks again before repeating a run with the same data, inventory, first period and horizon, or when another run was published since the form was opened.

A run that is under way can be cancelled (#636) on its own page and, for the run just started, on the list, also before a worker has taken it. It is for users with `forecast_runs.start`. A dialog asks first. The page then says that the cancellation was requested, reads the run every 5 seconds again, and says how it ended: cancelled, or done before it could stop.

The API keeps `published_at` when a newer run takes over, so both the list and a run's page compare the scope's runs to tell the published run from those it replaced. They read a run that is under way, or done and not yet published, by its id: every 5 seconds, then every 30 after five minutes, and only while the page is visible.

The data browser (`features/data`, #21) at `/data` shows, for each grain of the demand history, its [readiness score](02-data-platform.md#26-data-readiness-score) and the rows of its latest snapshot, from ClickHouse, a page at a time and with a search by code. It shows demand history only: other datasets are not in ClickHouse.

The members screen (`features/admin`, #413) at `/admin/members` lists a tenant's members and the people invited, and invites, changes roles and removes. It needs `users.manage`. The identity worker makes each change in the background ([ADR-0023](../02-adr/0023-identity-worker.md)): the screen reads its outcome every second, for a minute at most, and then reads the list again. A role change names the version of the member it was decided from (`If-Match`).

A member who came through the company's provider is marked, and one whose roles the provider's groups decide has no form for them.

The support access screen (`features/admin/support`, #551) at `/admin/support-access` lists what the Horizon team asked for: requests that wait, open accesses and past ones. It needs `support_access.manage`. A request shows the reason, the hours and what support would see; approving asks once more, declining and ending do not. The approval sends the version of the list that this screen shows (`LIST_VERSION`, beside its lines in `api.ts`), never one that the API names, so an old tab approves only what it showed (#595). Each approved access says what it covers. An answer that another admin gave meanwhile is shown, and each access links to its reads in the audit log.

The company sign-in screen (`features/admin/sso`, #546) at `/admin/sso` sets up [sign-in through a tenant's own provider](08-multi-tenancy-and-security.md#21-sign-in-through-a-tenants-own-provider), and needs `sso.manage`. It has the domains with their DNS records, what to register at the provider, the address people sign in at, and the connection with its pairs of group and role. Each change is followed as on the members screen, and one of the connection names the version it was decided from (`If-Match`). A client secret is held only in the state of the open form, which goes once it is sent; switching on or off sends the settings without it, and the API keeps the one it has. What signs people out asks first: removing a domain, other pairs, switching off. `tools/tests/test_web_labels.py` fails for a reason of failure without words.

The same screen has the company's directory (`ProvisioningCard.tsx`, #592), for who also holds `api_keys.manage` and `users.manage`: the address to set at the provider, its [keys](08-multi-tenancy-and-security.md#22-provisioning-by-a-tenants-own-directory-scim), how many people it lists and who still has access. Replacing a key makes a second one, and each shows its last call, so that the old one is revoked once the directory uses the new one. The confirmation before revoking says which of the two that is. A new key's text is shown as on the API keys screen, by the same component. The card reads when it opens, after a change and when asked; it does not poll.

The audit log screen (`features/admin`, #86) at `/admin/audit` shows the tenant's [audit log](08-multi-tenancy-and-security.md#10-audit-log), the newest first, and needs `audit.read`. Its filters (days in the browser's time zone, action, person, id of what was changed) are in the address, so a view can be reloaded and shared. Actions are in words: `tools/tests/test_web_labels.py` fails for one without them. A person is shown by address while they are a member, and by id afterwards.

The API keys screen (`features/admin`, #400) at `/admin/api-keys` lists the [API keys](08-multi-tenancy-and-security.md) of a tenant's own systems, makes and revokes them, and needs `api_keys.manage`. A new key's text is shown once and held only in the state of the open page: never in storage, the address, a log or a form field. Making a key cannot be repeated safely, so when the answer is lost the screen reads the list again and says that a key may have been made. As in the audit log, a maker is shown by address while they are a member.

The notifications (`features/notifications`, #444) are open to everyone signed in, like [the API's routes](09-api-design.md#2-resource-overview). The header links to `/notifications` with the unread count; the list opens what each one is about (its forecast run, the comment on its plan, the settings of the company sign-in), which marks it read, and `/notifications/preferences` turns each kind on or off, in the app and by mail. The count is read when the app opens, after one is marked read, and every 60 seconds while the page is visible and in use. After five minutes without a pointer or a key nothing is read until the user is back, since a read can renew the token and an idle user's session must go idle (§2.1). So the load follows the tabs in use, not the tabs open.

An invitation's mail leads to the home page, where a user without a role can accept it. The roles come with a token issued after the change is done, so the app renews its token and reads `GET /v1/me` at growing intervals, for a minute at most, until it shows them. Accepting takes a click: it is recorded as the invitee's act.

The plans (`features/planning`, #30) are at `/plans`, and one plan's grid at `/plans/$planId`, for whoever has `data.read`. §3 says how the grid works.

A plan's life is on the same pages (#415), with the steps of [planning engine §2](05-planning-engine.md#2-plan-version-lifecycle):

- **New plan** (`consensus.edit`) takes a scope and a name. The run is the scope's published one, which the screen shows with the unfinished plans already on it. The request carries an `Idempotency-Key`, so trying again makes no second plan.
- **Submit** (`consensus.edit`), only for a plan known to have no demand review (§3), and **send back, publish and freeze** (`plans.publish`), show only in the state each one starts from. Each asks for a confirmation that says what cannot be undone. Publishing names the version it replaces, warns when that one is newer, and says when the reader submitted the plan: the same person may do both.
- **Two people at once.** The confirmation reads the plan again as it opens, and the step names that revision (`If-Match`). When someone else moved the plan, the screen shows its state now. The revision does not cover the version that a publication replaces: the screen reads it again just before it sends, and when it changed it sends nothing and the publication starts again. In the instant that is left, the later publication supersedes the other.
- **A lost answer:** the screen reads the plan to know whether the step was taken.
- Each step shows its date, and "you" when the reader took it: the API has no names for the others.

**A new version from an earlier one** (#474) keeps its edits ([planning engine §5.4](05-planning-engine.md#54-replay-on-a-new-base)). Whoever has `consensus.edit` makes it on the page of a version in any state.

- **The forecast.** When the scope has published another run since, the form offers it, chosen beforehand, and the version's own. When it has not, or that cannot be read, the new version stays on the same run, and the form says why. As for a new plan, an `Idempotency-Key` makes a repeated request one version.
- **Made from.** The new version links to the earlier one, and says whether both are on the same run. Retention can delete the earlier version: `based_on` is then empty, and the page says nothing of it.
- **While the edits are applied,** the page asks for `carried-adjustments`, which answers `409 adjustments_pending` until all of them have ended: every 3 s, every 10 s after half a minute, only while the page is visible and for 5 minutes at most; then a button asks again. Until the answer, a line says that the table does not have all the edits, and neither the numbers nor the list of edits are read again on their own: a plan can have hundreds of them, and each would read every open row again. Then both are read again. An edit made meanwhile is said to come after them. When the report cannot be read, the line stays, and the reason is shown with a way to ask again.
- **Edits to look at again:** those that were not applied, with the reason, and those that add over 10 % more or less than in the earlier version, the API's default, with what they added there and add here. One that was undone since is marked. Everyone who may read the plan sees the list.

The inventory health screen (`features/inventory`, #112) at `/inventory` shows, for whoever has `data.read`, the newest stock balances next to the levels of a scope's published forecast ([inventory §9](06-inventory-optimization.md#9-outputs-and-ui)). It has tables only, no chart.

- **Groups.** How many item-locations are out of stock, at risk, in excess, healthy, without a balance or without levels, and their median coverage, by segment or by location. A group's name opens what is in it, by the other grouping.
- **Lists.** A count opens its item-locations under the groups, the worst first, and an item can be looked up by its exact code. One of them opens with a sentence that says why it is in its state, and the numbers behind it. Stock that is not in the forecast is said to be so.
- **Reads.** The groups are read once for each grouping. A list is read only when it is opened, since each read takes the whole tenant's item-locations. Both come 50 at a time.
- **The view is in the address:** scope, grouping, segment, location, and what the list is of.
- **The day of the balances** is always shown, with their age, and a warning when they are old. Without any, the screen leads to the uploads.

The purchases (`features/inventory`, #552) are at `/purchases`, for whoever has `data.read`; deciding and releasing take `recommendations.manage`. The rules are those of [inventory §6](06-inventory-optimization.md#6-replenishment-suggestions-p2).

- **The lists.** Proposed, accepted or rejected suggestions, in the API's order, 100 at a time, narrowed by exact item and location code. The list and the codes are in the address. A row's details say in a sentence how its quantity came about, and give the numbers behind it.
- **Decisions.** Up to 500 of those shown are accepted, rejected for a reason or taken back at once. The list is not read again after each: what was decided leaves it, so it keeps its place, and the next page is read when nothing is left.
- **Two people at once.** A request names the revisions on screen. When some changed, nothing is written: the screen shows what each one was and is, takes those out of the choice, and sends the others only when asked again.
- **How an action ended** is said once, on the list where the person is. Another list or filter clears it. An answer that arrives later is announced there without taking the focus, and that list is read again, since the action may have changed it (#597).
- **A lost answer:** the same request can be sent again. When the API then says that every suggestion is already as this person asked, the screen says that it is done. A release sends its `Idempotency-Key` again. Closing its dialog reads the list again, and a release of all keeps its key until an answer says what became of it, so that opening the dialog again cannot make a second one: when it was made, the screen says so, and that what was accepted since is still in the list.
- **Automatic calculations** (#598). Every list says whether they start by themselves. Whoever may decide turns that on or off with one button, without a confirmation since it can be undone, and is told what each does; others only read it. After a change that the API refuses, or whose answer was lost, the setting is read again and what is saved is shown; when it cannot be read, the screen says that it is not known. The last change wins, since the API names no revision.
- **Releases** are made from the accepted list, of the chosen ones or of all, after a confirmation that says it is for good. `/purchases/releases` lists them, the newest first, each with its file (`lib/ExportButton.tsx`, which the forecast review uses too).

The policy simulations (`features/inventory`, #564) are at `/inventory/simulations`, for whoever has `data.read`; asking for one takes `inventory_policies.manage`. What they calculate is in [inventory §7](06-inventory-optimization.md#7-policy-simulation). None of the screens saves a policy.

- **The list** has the earlier ones, 50 at a time, the newest first. The stock page leads to it.
- **The form** (`/new`) asks for one: a completed run, the segments, location or item to compare on, and one to three policies. An empty field stays as the run has it. `?run=` chooses the run, from its review, and `?from=` fills the form in from an earlier simulation, so that one that was too large is narrowed without typing it again. The `Idempotency-Key` belongs to what the form says, so a request whose answer was lost can be sent again.
- **While one runs,** it is read every 5 s, every 30 s after five minutes, after the first read only while the page is visible, and for six hours at most; then a button asks again. Its end is announced once, and the focus stays where it is.
- **The comparison** has tables only: all the measures in all, then a table for each measure by segment, always with a column for each policy and the current one first. Under each value is the difference that the API gives, which a screen reader hears in words. No colour says which is better: less stock and more service pull in opposite ways.
- **Said on the page:** that the numbers compare policies and promise no service level, what was left out and why, and what has no unit cost. A value that is missing says why. No currency is named, since the API does not say which one it is.

The suppliers (`features/suppliers`, #650) are the customer's side of the [supplier portal](#23-the-supplier-portal), at `/suppliers`, for whoever has `data.read`. `suppliers.manage` makes suppliers and lets their people in, and `supplier_shares.manage` decides what they get and sends it. Only the first sees the people, whose addresses the API gives to nobody else.

- **A supplier's page** has each forecast that is shared with it: the copy that it reads, who sent it, how many people opened it, whether a newer plan is published, and the copy that waits to be sent. Who sent it is an address for whoever may read the members, and "you" or "someone else" for the others.
- **What is shared** is written as codes, one in each line, so that a column of a spreadsheet can be pasted, with the supplier's own code beside. When the locations are shown one by one, the form warns that the supplier sees the demand of each. A change names the version that was read (`If-Match`).
- **The preview is the supplier's own table** (`forecast/` of `packages/web-kit`), with the lines of the copy that will be sent, and not of the plan.
- **The confirmation** repeats the supplier, the items and the periods, and says that what was read cannot be taken back. The focus starts on the button that sends nothing.
- **A copy that is out of date** is not offered to be sent, and the page offers to prepare it again. The app compares the share and the last published plan; an edit of the plan is seen by the API alone, which refuses the sending (`supplier_copy_outdated`).
- **A lost answer:** a sending is not repeated. The app reads the copies, and takes them as sent when they are open and this person sent them.
- **Several at once** (`/suppliers/send`): up to 200 copies, sent together or not at all. The worker prepares them in order, so the app reads only the first that is not ready, every 2 s and every 15 s after two minutes, while the page is visible. The numbers of one are drawn at a time.

The upload screens (`features/data`, #394) take a CSV or XLSX file to a loaded dataset: `/data/uploads` lists the uploads, `/data/uploads/new` sends one, and `/data/uploads/$uploadId` opens at the step the upload is at: its check, the columns to map, the load, its quality report ([data platform §2.2](02-data-platform.md#22-data-quality-rules)), or what to fix. Reading needs `data.read`; sending, mapping and loading need `data.ingest`.

- The browser sends the file straight to the object store with the upload's link, and never the user's token. The store must allow the app's origin (CORS, #383).
- The mapping form is built from `GET /v1/datasets`, so a new column of a contract appears in it. Its label comes from the catalogues; `tools/tests/test_web_labels.py` fails without one.
- The status is read every 2 s until it is final, for 5 minutes at most; then the page offers to read it again. A failure that may pass does not stop the reading.
- A load can stop without a result, for example when Temporal was down as it was asked for. After one minute the page offers to resume it, which asks for the same dataset and mapping again; a load that still runs is not started twice.

### 2.1 Sign-in and route guards

The app signs users in at the environment's Keycloak ([security §2](08-multi-tenancy-and-security.md#2-identity)) with OIDC Authorization Code + PKCE (`session/session.ts` of `packages/web-kit`, on `oauth4webapi`). Nothing of the app renders before `GET /v1/me` has said who is signed in. The one exception is the developer portal, `/developers` ([API §7](09-api-design.md#7-documentation)): it is outside the router and the sign-in, holds nothing of a tenant and asks the API nothing.

| Topic | Rule |
|---|---|
| Tokens | In the tab's memory only: never in localStorage, sessionStorage, a cookie or a URL. sessionStorage holds the sign-in in progress (state, nonce, PKCE verifier, page to return to) until its callback, and the alias of the organization last used. |
| Reload, new tab | The app goes through Keycloak, whose session cookie answers without a password: 30 minutes idle, 10 hours at most. |
| Refresh | When a call needs it: 30 s before the token ends, and once after a 401. Also while an invitee waits for the roles of an invitation they accepted (§2). All callers share one refresh, since a refresh token works once. No timer refreshes it, and the one that counts unread notifications stops for an idle user (§2), so their session goes idle. |
| End of the session | When Keycloak refuses the refresh, or the API a fresh token, the app offers to sign in again and returns to the same page. While Keycloak is only unreachable, the session is kept. |
| Sign-out | Forgets the tokens in every tab of the app, then ends the Keycloak session. |
| Several organizations | Each page load asks for the scope `organization:*`. A user of one organization gets the session's token at once. A token that names several is dropped, never sent to the API, and the app asks again, within the Keycloak session, for the organization this tab used last (`organization:<alias>`) or, without one the user still belongs to, for their choice on Keycloak's selection page (`organization`). When that token names none, the app asks once more. A 401 after that is final: the account has no organization here. |
| Switching organization | The shell offers it only to a user of several. The app unmounts and forgets its tokens and data, then opens Keycloak's selection page; no password within the Keycloak session. When that session had ended, the password comes first and the choice right after it. The user returns to the same screen without its record or filters, which are the previous organization's. Other tabs stay in theirs. |
| Guards | Each route names who it is open to (`staticData.openTo`): a permission, or everyone signed in. The shell checks it against the permissions of `GET /v1/me` before the screen mounts and hides the navigation entries that are not open. A route that names nobody is shown to nobody, and a test fails for it. The API still enforces every permission. |
| Downloads | Fetched with the token and then saved: a link the browser opens itself carries no token. The API redirects to the object store, which must allow the app's origin (CORS). |
| Content-Security-Policy | nginx sends it with every answer (`infra/docker/web/headers.inc`): scripts from the app's own files only, no framing, and requests only to the app's origin, the identity provider (`web.signIn.issuer`) and the object store (`web.objectStore.origin`). A screen that needs another origin changes the policy. The dev server sends none. |

The issuer is the environment's, not the build's: the app reads it from `/config.json`, which the `web` chart renders from `web.signIn.issuer`. The dev server uses the local stack's Keycloak, unless the local API runs with a development tenant ([security §4.1](08-multi-tenancy-and-security.md#41-where-the-tenant-context-comes-from)); the production build has no such exception.

**In Excel** (#143) the pane has a session of its own, with the same client. Office shows the pane in a frame or an embedded browser, where Keycloak's pages do not open, so the sign-in runs in a dialog of Office:

- The pane makes the state, the nonce and the PKCE verifier, and opens `/excel/dialog.html`. That page goes to the environment's Keycloak and to no other address, and comes back with the code.
- The dialog gives the code to the pane, which exchanges it. The code is of no use without the verifier, which never leaves the pane.
- The tokens are in the pane's memory only: never in storage, in the workbook, in a message or in an address. So closing the pane ends its session, and opening it again needs the button, not always the password.
- Somebody of several organizations chooses one in the same dialog. Somebody who signs in with their company's own provider types the company's code.
- Signing out sends no ID token, since it would be in an address: Keycloak asks for a confirmation.

`/excel/` loads Microsoft's Office.js, from Microsoft's address, which changes without notice and so has no integrity hash. It is on the app's origin, so it is trusted as the app's own code there. The Content-Security-Policy allows it under `/excel/` and nowhere else, and only the pane may be framed, by Office's addresses (`infra/docker/web/excel-origins.inc`).

### 2.2 The internal admin console

`apps/console` (#548) is the app of the [admin console](09-api-design.md#the-internal-admin-console), for the Horizon team only ([ADR-0031](../02-adr/0031-platform-admins-and-the-admin-console.md)). It is an app of its own and not a part of `apps/web`, so neither ships the other's code. It shares the design system and the session through `packages/web-kit`.

- **Sign-in** is that of §2.1, in the realm `horizon-platform`, as the client `horizon-console-web`: a password and a security key. The realm has no organizations, so the app asks for the scope `openid` alone, and the token carries no name to show. The first call, for the plans, says whether the person is a platform admin; without the role the app shows nothing but the way out.
- **Its client** is generated from the console's own contract, `api/console.openapi.yaml`. The app calls `/console/v1` on its own origin.
- **Deployed** (#571), it has an image of its own (`infra/docker/console-web.Dockerfile`): nginx with the built app, in one pod with the service, to which it sends `/console/`. It sends the headers of the customers' app, from the same file, and its Content-Security-Policy allows the identity provider and no object store. nginx does not compress: that would make the `ETag` weak, and no change would match it. The pod has no address ([runbook](../04-operations/admin-console.md)).
- **`/tenants`** lists the tenants by short name (slug), 50 at a time. A search by the start of the slug is kept in the address.
- **`/tenants/$tenantId`** shows a tenant's plan, its limits and whether each is the plan's or its own, and this month's usage.
- **A change of plan or limits** takes two steps. The form leads to a comparison of each value before and after, which warns when this month's peak is already over a new limit, and when a smaller plan would keep frozen plans for less time. Only the comparison sends, with the version that it was made from (`If-Match`).
- **Feature flags** (#549) are a card of the tenant's page that loads by itself: each flag, whether it is on, who decided it (the environment, the tenant or Horizon) and by when it leaves the code. A decision shows what the tenant has and will have, and is sent only when confirmed. What follows on two people at once and on a lost answer holds for it too (`api/confirmed.ts`).
- **Two people at once.** When somebody else changed the plan meanwhile, nothing is written. The screen shows what the plan was when it was opened, what it is now and what was asked for, and sends that only after another confirmation, against the new version.
- **A lost answer:** the screen reads the tenant again. When the change is there, it says so. When it is not, it does not claim that nothing was saved, since the request may still be under way. Confirming again is safe: the version has moved if the change was made.
- **Support access** ([security §2.3](08-multi-tenancy-and-security.md#23-support-access), #551). A tenant's page lists its accesses and asks for one, with a reason and hours. `/tenants/$tenantId/support/$accessId` shows what the approved list has while the access is open: forecast runs and data loads and, since version 2 (#595), plans, schedules, settings, agents, source mappings, webhooks and their deliveries, each behind a button of its own. Since version 3 (#596) a run and a plan have a button "Numbers": in a run, one series found by its codes, as a table with its range and its history a page at a time; in a plan, 50 series at a time with the forecast and the plan's value, and any of them opened as one series. The codes that are typed go in the body of a request. What is not loaded is said to be so, and nothing loads it. An access approved for an earlier list offers what that list has and says why. The page has the hour of the end of the access, the reads used and a line that says that each look is recorded. It reads only what is opened, never by itself again, since each read is an entry in the customer's log. Every 15 seconds it asks for the state of the access, which reads nothing of the tenant's. When that is not open, or no answer comes within 10 seconds, it clears what it shows, and only a click opens it again.
- **Asking for a tenant** (#550). `/tenant-requests/new` takes a name and a slug, then shows both and says that the slug stays for good; only that second step sends. `/tenant-requests/$requestId` reads the request again every 3 seconds until it ends. It says in words why one failed or when the next attempt is, and warns when nobody has worked on it for 5 minutes. A failed one can be asked for again there, or leads to the one that repeated it. `/tenant-requests` lists them.
- **Languages:** pt-BR and English, those of its realm. The rules of §5 hold for both.
- **Content-Security-Policy:** scripts and requests to its own origin and the identity provider only. The end-to-end test runs the production build under it. It is not deployed yet: its image and its private address are the next part.

### 2.3 The supplier portal

`apps/portal` (#611) is the app of the [supplier portal](09-api-design.md#the-supplier-portal), for people of a customer's suppliers ([ADR-0036](../02-adr/0036-let-suppliers-in-through-a-door-of-their-own.md)). They are strangers to the product, so the app ships nothing of `apps/web` or `apps/console`. It shares the design system and the session through `packages/web-kit`.

- **Sign-in** is that of §2.1, in the realm `horizon-suppliers`, as the client `horizon-portal-web`, with the scope `openid` alone: a password and a one-time code or a security key.
- **Its client** is generated from the portal's own contract, `api/portal.openapi.yaml`. The app calls `/portal/v1` on its own origin.
- **Every page says that the numbers are expected demand and not an order,** the sign-in and the error pages too: the line is in the frame around them.
- **`/`** lists the customers that let the person in. An invitation that waits has its button there.
- **`/customers/$customerId`** lists what the person's supplier reads from that customer, and **`/customers/$customerId/forecasts/$forecastId`** shows one: what it covers, when it was sent, and its lines. An address holds ids only, and the title of a page says what kind of page it is: neither holds the name of a customer.
- **The lines are a table** with a caption, row and column headers, and the item always in view. It shows 200 lines at a time, by cursor: a page takes the place of the one before, so the browser never draws more than that; going back asks for nothing again. A new page is announced, and the focus stays on the button that asked for it.
- **A forecast can be replaced or withdrawn while it is read.** Its lines then come back empty, as they do when the access ends. The app compares what it got with the number of lines that the forecast has, and takes the table away and says so, rather than show an end that is none.
- **Not deployed yet.** No image has it: its image and its address are `p3-cpfr-portal-deploy`, and a test fails when an image takes the app in before.
- **The customer's side**, where a forecast is prepared and sent, is in `apps/web` (§2).

## 3. The planning grid

The grid is the most important screen.

**Implemented** (`features/planning`, #30, #432, #426, #508, #509, #528): reading a plan version, with its ranges, its locks and its comments, editing it, locking its cells, and commenting on them. It shows one measure, `consensus`: the forecast with the plan's edits.

- **Rows.** Any levels of the four hierarchies, each inside the one before; at first, the products from the top down to the items. Opening a row asks `grid:query` for the rows inside it, 200 at a time, and closing it keeps them. A view with many open rows reads 4 of them at a time, and waits when the API is busy or the rate limit is reached.
- **One kind of demand.** A plan with several shows one at a time, orders first, then shipments, invoices and point of sale. A line above the table always says which one, and a field changes it, keeping the levels, filters and open rows (#427).
- **The view is in the URL:** levels, open rows, filters, period length, dates, the kind of demand and whether the ranges show. What the plan's hierarchies do not have is left out. A view whose address would be too long to load again (6,000 characters) is refused with a message.
- **First opening.** While the API answers `409 grid_not_ready`, the screen says that the plan is being prepared and asks again every 3 s, for 5 minutes at most.
- **Only the visible cells are in the page.** The table is one stop of the Tab key (`role="treegrid"`), and `aria-activedescendant` names the current cell, which stays in the page when it scrolls away. Arrows, Home, End, Page Up and Page Down move it, with Ctrl to the first and last rows. Right opens a row, Left closes it or goes to the row it is in, and Enter does what the row's button does.

**Editing** (#432) is for whoever has `consensus.edit`, on a draft. Everyone else sees the same grid, read-only, and the list of edits.

- **Typing.** Enter, F2, a digit or a double click on a number opens a field over it; Enter previews, Esc gives up. The text is a new total (`set_total`), read as the user's language writes numbers. Separators in the wrong place, such as `1.5` in pt-BR, are refused and never guessed.
- **What it changes.** The series inside the row that pass the filters, in the column's periods that the dates let through (`cellOf` in `edits.ts`). The dialog says when filters or dates narrow it.
- **The preview** is a dialog with the totals now and after, how many series change, leave zero, go to zero and stay at zero. It asks for a reason. The edit carries the `seq` of that preview as its `base_seq`.
- **How the total is shared** (#497). The dialog offers the three rules of [planning engine §5.1](05-planning-engine.md#51-disaggregation) in plain words, with one example for all: by what each series has now, equal parts, or by what each one sold, in the 4, 13, 26 or 52 weeks before the plan, or 3, 6 or 12 months, or 28, 91, 182 or 365 days. The preview's `bucket` says which of these fit; without it, as from an API before 0.23, only a year is offered. Every dialog starts with the first rule. A choice reads a new preview 300 ms after the last one, and only the preview on screen can be confirmed. For a total of zero, or a cell of one series, the rules give the same, and the other two are disabled. The screen sends only totals, which every rule takes; a factor or an amount taken away fits the proportional rule alone.
- **What may surprise is said above the reason:** series that leave zero by a rule that was chosen, and a fallback of the proportional rule to the forecast, the last year's sales or equal parts. When series go to zero while the total does not, or when the fallback is equal parts, a box has to be ticked before the edit is confirmed, again for each preview.
- **While the sales history of a plan loads** (`409 grid_not_ready`), the dialog says so and asks again every 3 s, for 5 minutes at most. Another rule can be chosen meanwhile.
- **Two people at once.** On `409 adjustment_stale` the dialog reads a new preview, shows the edits made meanwhile and asks again; the focus goes to that warning, so that a second Enter confirms nothing. Edits newer than the grid's numbers are shown the same way. While an earlier edit of the same numbers is being applied, the dialog waits for it, since the API would refuse the total.
- **A lost answer:** trying again sends the same request with the same `Idempotency-Key`, and the reason and the rule can no longer be changed.
- **Pending, applied, refused.** The cell keeps its number until the edit is applied: a total that can still be refused must not look saved. A status line says where the edits are. The list of edits is read every second, every 5 s after half a minute, only while the page is visible and for 5 minutes at most; then a button asks again.
- **Reading the numbers again.** When an edit ended that the grid does not have, or its pages are of before and after one, all its loaded pages are read again and changed at once. Open rows, the scroll and the current cell stay.
- **The list of edits** has each one's date, author ("you", or another person: the API has no names), scope by code, how it was shared, reason and state. An applied edit can be undone, with a reason. When later edits stand on it, the dialog names those to undo first.

**Locks** (#508, [planning engine §5.6](05-planning-engine.md#56-locks)): everyone who sees the plan sees them. Whoever has `consensus.edit`, on a draft, locks and unlocks, always with a reason.

- **The marks.** A filled padlock and a hatch for a cell that is locked, an outline for one locked in part. A screen reader hears "locked" or "3 of 12 series locked" after the number. A bar above the table says it in full for the current cell, and for a whole row when its name is the current cell.
- **What is not known never looks free.** While the locks are read a cell without a mark shows "…", and "?" when they could not be read, with a way to ask again. The marks of before stay until the new ones come. The API decides every edit in any case, and a number can still be typed in a locked cell.
- **What is asked.** `GET …/locks` first, which has all of them. With none, `grid:locks` is not asked. With some, it is asked after the numbers, for the pages in sight, 2 at a time, and again only after a lock or an unlock was applied.
- **Lock and unlock:** `L` and `U` in the table, or the two buttons of the bar. On the name of a row, all the periods of the view. A lock over a number that changed since shows the new one and the edits in between, and asks again (`409 adjustment_stale`).
- **The locks in force** are in a card, each with its button. `U` opens the lock that has exactly the cell's scope and periods. When others hold the cell, whatever their level, the card shows those alone (#520), asked of `locks:query`, with a way back to all of them. It says so while it reads and when none is left. When they cannot be read it shows every lock and a way to ask again. An answer for another cell is dropped, and another view goes back to all the locks.
- **In the preview** of an edit around locks: what the locked cells have, what the others go from and to, and how many series are locked. A total under what is locked is refused with the lowest one possible. A total of exactly that has to be ticked. When the edit needs an unlock that is being applied, the dialog waits for it and asks again.
- **A large edit** takes minutes at 2,000,000 series: after 30 s, the status line says so, and that the page can be left.

**Comments** (#509, [planning engine §5.7](05-planning-engine.md#57-comments)): everyone who sees the plan reads them. Whoever has `comments.write` writes, in any state of the plan.

- **The panel** is at the side and not modal (`SidePanel` in the design system): the grid stays in use beside it, and under 768 px it covers the page. `C` in the table opens it, or the button of the bar, or the button of an edit in the list. On the name of a row, it has all the periods of the view. It says in words what the comments are on, and stays on that when the current cell moves.
- **What it shows.** The comments, the newest first, 50 at a time, each with its periods, since a month has those on its weeks. The replies are read when they are opened, the oldest first. A comment that was deleted and has replies keeps its place.
- **Writing.** Ctrl+Enter sends. The same words sent again after a lost answer have the same `Idempotency-Key`. What was typed and not sent stays, with that key, for each cell, edit or thread while the page is open.
- **Deleting** (#528). Offered to the author of a comment or a reply, and to whoever has `users.manage`. A dialog asks first, for there is no undo, and the text goes only once the API has answered. Then the thread's first comment is read again: it says whether its place stays, empty, or has gone. The focus goes to that place, else to the next comment, the one before, the thread of a reply, or the text field. After a lost answer it is safe to try again: a `404` then counts as deleted.
- **Mentions.** "@" and two letters of an address look for people (`GET …/people`), 300 ms after the last key. Arrows choose, Enter or Tab takes, Esc closes the list and not the panel. The field shows the address, and what is sent has the place, `@[1]` (`mentions.ts`). Only people chosen from the list are mentioned.
- **The marks.** A speech bubble in the cells that have comments, with their number for a screen reader and in the bar. `grid:comments` is asked after the numbers, for the pages in sight, 2 at a time, and again after a comment is written or deleted here. Those that other people write meanwhile show in another view, or when the page is loaded again (#109).
- **From a notice.** `/plans/{id}?comment={comment_id}`, which the mail has too, opens the panel on what the comment is on, with its thread first and open, and the focus on the comment. `comment` is not part of the view: it leaves the address when the panel closes, or opens for something else.

**Demand review** (#525, [planning engine §2.1](05-planning-engine.md#21-demand-review)): a card above the grid, for everyone who sees the plan. It has the deadline, whether it has passed, and each owner with when they signed.

- **Setting it.** Whoever has `consensus.edit`, on a draft, chooses 1 to 10 owners and a deadline in the browser's time zone. The owners are looked for by address, among those who may approve (`GET …/people?may_approve=true`). The form says when other owners make everybody sign again. A deadline that was not touched stays, also one that has passed.
- **Signing off.** An owner with `stages.approve` signs, after a confirmation, the `seq` that the numbers on screen have. The button waits until they include the newest edit. The sign-off is of the whole plan, and the confirmation says so when filters or dates narrow the view.
- **When the plan changed** (`409 demand_review_stale`, or a newer edit seen before) nothing is signed: the confirmation closes, the numbers are read again, and the owner has to ask again. After a lost answer the review itself says whether it was signed.
- **No direct submission.** "Submit" is offered only once the plan is known to have no demand review.
- **Reading it again:** as a form opens, after each step here, when the plan moves, and when the page knows of a newer edit. What others sign meanwhile is told live (§4).

**Value added by the edits** (#543, [planning engine §6](05-planning-engine.md#6-forecast-value-added-fva)): a card above the grid of a frozen plan, for everyone who sees the plan. On a published one it only says when the plan freezes by itself and what comes then. In the other states there is no card.

- **What it shows.** Whether the edits brought the plan closer to what was sold, in a sentence, then the error of the forecast, that of the plan and the difference. A field chooses the level, and opens on each series on its own. A plan with several kinds of demand follows the one of the grid. The periods are in a table that opens.
- **A gain and a loss** differ by the sign and by a word, "closer" or "further"; the colour only repeats it. What rounds to zero is "about the same". Where nothing was sold the numbers are in units.
- **Who edited.** The reader first, then the others by address, never by result, since this is no ranking. What the API gives as one is "Edits of the others, added together", which names nobody. A line says that the numbers do not assess a person.
- **How much it says.** The part of the plan that was compared, how much was left out as missing or censored, and whether the result is final. A warning stands above the people when one period alone, or less than half of the plan, was compared. When all of it was left out, the card says so and shows no numbers.
- **No result yet:** one sentence for each `awaits` of the API. Without one, it says what has to happen first.
- **Reads.** One as the page opens, and one for each level chosen, or when the kind of demand changes or becomes known. When the plan's kinds of demand cannot be read, the card asks for the one that the grid shows. Nothing is asked again on its own: a result changes once a week at most.

**Ranges** (#426): a switch above the table, off at each new visit, shows the low and the high value of `grid:ranges` ([API §4](09-api-design.md#4-bulk-data-endpoints)) in a second line under each number. While it is off, nothing is asked. Rows and columns are larger while it is on.

- **The numbers go first.** Each page of rows on screen is asked for its ranges when no request for numbers waits, from the top down, 2 at a time; until then the line shows "…". Those read stay while the view does, also when they come after the switch was turned off. A failure is one message with a way to ask again, and the numbers stay.
- **What they do not cover is said in words:** what a range means and that the largest groups cannot be checked, beside the switch; "not tested" in the header of the weeks past the run's backtest; "4 of 12 measured" under the number of series; "no range" in a cell. Months and quarters are not asked for. For a run without ranges the first answer says so, and no other row asks.
- **Beside edits.** The range is the forecast's, and an edit does not move it. Under a number that an edit changed, the line says "forecast 65,012 – 80,144", and a screen reader hears both numbers. The numbers are read again after an edit, the ranges are not. While a number is typed, its range stays in sight under the field.

Requirements and design of the whole grid, edits included:

| Requirement | Design |
|---|---|
| Hundreds of thousands of rows | Only the visible cells are in the page; expanding a hierarchy node fetches its children through `grid:query` |
| Any hierarchy level as rows; week / month / quarter as columns | Grid state (row dimensions, levels, filters, measures, periods) is a typed object serialised in the URL; the backend compiles it to a ClickHouse query |
| Edit an aggregate and see it spread | Edits produce `set_total` adjustments, applied by the worker. The grid shows the new numbers once they are applied, and says until then that an edit is pending. The live state of the version (§4) says when to read the list and the numbers again |
| Excel-like productivity | Range selection, copy / paste (paste produces a `paste_grid` adjustment), fill handle, keyboard navigation, formulas in edit cells (`=+10%`, `=*1.05`, `=1200`) |
| Context everywhere | Cell side panel: history (adjustment timeline), comments, explanation, accuracy for that scope, fan chart |
| Locks and permissions visible | Locked cells hatched, with a padlock, and explained in words above the table (#508); read-only cells greyed; tooltip explains why (role, scope, stage) |
| Exceptions first | Default view filtered to exceptions ranked by impact; "show all" is one click away |

### 3.1 Performance budgets

| Interaction | Budget (p95) |
|---|---|
| Initial page load (cached assets) | < 1.5 s to interactive |
| Expand a node / scroll a block (≤ 200 rows × 52 columns) | < 300 ms |
| Adjustment reflected in all visible cells | < 1 s for small scopes, < 3 s up to 50 k leaves |

## 4. Real-time collaboration

**Implemented** for plan versions (#109, `lib/live.ts`, `features/planning/useLivePlan.ts`), on the socket of [API §5](09-api-design.md#5-events-websocket-and-webhooks). Later: the topics `job:{id}` and `notifications`, and comments.

- **One WebSocket per tab**, for every topic that its page follows. It opens with the first and closes 2 s after the last.
- **After a gap** the client follows its topics again, and the server answers each with its state now. A state that is behind or the same as the page changes nothing. Reconnections wait 1 s, then twice as long each time up to 30 s, with jitter. A socket that outlives its token was lost without a word, and is given up.
- **An idle session goes idle.** The socket gets a newer token only when the person gave a sign in the last 5 minutes. Otherwise it ends with its token, and opens again with the next sign (§2.1).
- **Reading again.** The list of edits is read when it is behind the `seq` or the `settled` of the state, and the numbers after it, once for however many edits came. An edit made on the page is read at once, one of somebody else after a wait that grows with the number of viewers (`pace`) and with the open rows. A hidden tab waits until it is looked at.
- **Without the socket** the page works as before it existed: it follows the edits it knows of, and shows nobody.
- **People.** A list above the grid, by address, and a mark on the cell that somebody is on: a letter, or how many they are, with a pencil for whoever edits. The words are there for a screen reader, and in the bar for the current cell. Somebody is editing while they type in a cell or have a dialog open.
- **Said aloud:** how many edits of others came in, each time that the numbers were read. Not who comes, goes or moves.

## 5. Internationalisation and localisation

- Languages: **pt-BR (default)**, en, es-419. Every string goes through the message catalogue; CI fails on missing keys.
- The user's choice is on their profile, per tenant (`PUT /v1/me/locale`), so it follows them to every browser. After sign-in the app applies it; local storage (`horizon.locale`) is a copy for the pages before sign-in. Until the user chooses, the copy or the browser's language applies.
- Number and date formats from the user's locale (`1.234,56` in pt-BR); currency from the tenant / measure. es-419 has no single format, so its numbers and dates follow the country in the browser's first Spanish tag (`1,234.56` in es-MX, `1.234,56` in es-AR).
- Domain terms are translated consistently using the [glossary](../glossary.md) (for example "consensus forecast" → "previsão de consenso").
- Tenant fiscal calendars (4-4-5, fiscal year start) drive period labels.

## 6. Accessibility

WCAG 2.2 AA for all non-grid screens of the three apps; the grid supports full keyboard operation and screen-reader announcements for cell values and edit results. Colour is never the only carrier of meaning (patterns for locks, icons for exceptions). Colour palettes for charts are checked for colour-vision deficiency.

## 7. Delivery

- Today the `web` role of the `horizon` chart serves the built assets on every substrate: unprivileged nginx in the cluster (`infra/docker/web.Dockerfile`), hashed files cached for a year, `index.html` and `config.json` (§2.1) never, behind the environment's gateway, which routes `/api` to the API on the same origin. That is the only option on `oci-compact`, which has no CDN.
- Production target, once `aws-managed` has its edge (CloudFront and WAF, M1.6): built assets uploaded to S3 and served by CloudFront with immutable hashed file names; `index.html` with short cache. The chart's `web` role then stays for the environments without a CDN.
- Feature flags fetched at boot, and again when the user's permissions change (`GET /v1/feature-flags`, `useFlag` in `app/flags.tsx`); UI hides features the tenant is not entitled to or that are off (the API still enforces). A flag is off until they load and when they can't be read.
- Front-end errors and Web Vitals sent to Sentry and our telemetry pipeline (no plan values in error payloads).
