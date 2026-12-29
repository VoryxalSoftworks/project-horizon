/** The end-to-end test of the admin console: a real browser, Keycloak, the console's service and PostgreSQL. */
import { defineConfig } from "@playwright/test";

import { APP, CHANNEL, DEPLOYED, SERVICE } from "./e2e/environment.ts";

export default defineConfig({
  testDir: "e2e",
  testMatch: "*.e2e.ts", // not `*.test.ts`, which Vitest runs
  outputDir: "test-results",
  reporter: [["list", { printSteps: true }]],
  workers: 1,
  retries: 0, // a test that passes the second time hides what failed the first
  forbidOnly: true,
  timeout: 2 * 60_000,
  expect: { timeout: 30_000 },
  use: {
    baseURL: APP,
    channel: CHANNEL,
    locale: "pt-BR",
    actionTimeout: 15_000,
    navigationTimeout: 30_000,
    trace: "retain-on-failure", // everything in it is synthetic: e2e/person.ts takes a local Keycloak only
    screenshot: "only-on-failure",
  },
  webServer: DEPLOYED
    ? undefined
    : [
        {
          command: `uv run --project ../../backend --no-sync uvicorn horizon_console.app:app --port ${new URL(SERVICE).port}`,
          url: `${SERVICE}/readyz`,
          timeout: 90_000,
        },
        {
          // The production build, as an image would hold it, under the policy of a deployed one (vite.config.ts).
          command: "vite build && node e2e/writeConfig.ts && vite preview",
          url: APP,
          timeout: 90_000,
        },
      ],
});
