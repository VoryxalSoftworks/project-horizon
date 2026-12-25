/** The end-to-end test of apps/web/e2e (docs/03-engineering/testing-strategy.md §4), for any environment's address. */
import { defineConfig } from "@playwright/test";

import { environment } from "./e2e/environment.ts";

const { url, hostRules, channel } = environment();
const local = ["127.0.0.1", "localhost"].includes(new URL(url).hostname);
// A trace and a screenshot can hold the password, tokens and data typed or shown. Only a local address, whose data and
// users are synthetic, keeps them: CI artefacts of a public repository are public.
const keep = local ? "retain-on-failure" : "off";

export default defineConfig({
  testDir: "e2e",
  testMatch: "*.e2e.ts", // not `*.test.ts`, which Vitest runs
  outputDir: "test-results",
  // A failure also leaves the page's text, with what was typed, whatever `trace` says.
  preserveOutput: local ? "failures-only" : "never",
  reporter: [["list", { printSteps: true }]],
  workers: 1,
  retries: 0, // a test that passes the second time hides what failed the first
  forbidOnly: true,
  timeout: 6 * 60_000,
  expect: { timeout: 15_000 },
  use: {
    baseURL: url,
    channel,
    locale: "pt-BR",
    actionTimeout: 15_000,
    navigationTimeout: 30_000,
    trace: keep,
    screenshot: local ? "only-on-failure" : "off",
    launchOptions: { args: hostRules === undefined ? [] : [`--host-resolver-rules=${hostRules}`] },
  },
});
