<!-- Link the work item this PR completes. The `horizon/dependencies` check fails unless
     the PR closes a work item that you have claimed and whose prerequisites are done. -->
Closes #

## What and why

## Acceptance → evidence

<!-- One line per acceptance criterion of the work item: the test or check that proves it. -->
- 

## How it was tested

<!-- Tests added or updated; manual checks; screenshots for UI changes. -->

## Checklist

- [ ] Tier (ai-workflow §3): 1 / 2 / 3. Tier 2–3 issue has `plan:approved` (the `horizon/approval` check verifies it)

- [ ] Tenant context and permissions are respected (no query without `tenant_id`)
- [ ] Scale (coding-standards "Engineering and scale"): what bounds the work at the largest size, and the measurement if the path has a time budget; or `none` and why
- [ ] Migrations are backward-compatible (expand / contract)
- [ ] Telemetry added; no business values in logs
- [ ] Docs updated (`docs/01-architecture`, ADR if a significant decision changed)
- [ ] User-facing strings are in i18n catalogues (pt-BR, en, es-419)
- [ ] No secrets, credentials or customer data in code, fixtures or logs
