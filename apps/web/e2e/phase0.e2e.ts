/**
 * The Phase 0 path in a browser (issue #87): sign in, load a synthetic ERP extract, forecast it, review the run and
 * download its forecast. The tenant and the user are made before, so the same test runs against any environment.
 *
 * It waits for what a screen shows or the API answers, never for a time.
 */
import { readFile } from "node:fs/promises";
import { basename } from "node:path";

import { expect, test, type Page } from "@playwright/test";

import texts from "../src/i18n/pt-BR.json" with { type: "json" };
import { account, required } from "./environment.ts";
import { totp } from "./totp.ts";

/** The columns of the extract (SD2, horizon.synthetic.erp_export) by the data they hold. */
const COLUMNS = {
  period_start: "D2_EMISSAO",
  item_code: "D2_COD",
  location_code: "D2_FILIAL",
  customer_code: "D2_CLIENTE",
  channel_code: "D2_XCANAL",
  quantity: "D2_QUANT",
  value: "D2_TOTAL",
} as const;

/** As small as the API's own check (backend/tests/migrations/workflow.py), so the run takes seconds. */
const HORIZON = 4;
const BACKTEST = { horizon: 4, step: 4, decision_lag: [2, 3], origins: 3 };

const DAY = 86_400_000;

const starting = (text: string) => new RegExp(`^${text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`);

function rowsOf(csv: string): Record<string, string>[] {
  const [header = [], ...rows] = csv
    .replace(/^\uFEFF/, "")
    .trim()
    .split(/\r?\n/)
    .map((line) => line.split(",").map((cell) => cell.replace(/^"|"$/g, ""))); // codes and numbers: no comma in a cell
  return rows.map((row) => Object.fromEntries(header.map((name, at) => [name, row[at] ?? ""])));
}

/** The Monday after the extract's last week: the first period to forecast. */
function firstPeriod(extract: string): string {
  const last = rowsOf(extract)
    .map((row) => row[COLUMNS.period_start] ?? "")
    .reduce((one, other) => (other > one ? other : one));
  const day = Date.parse(last.replace(/^(\d{4})(\d\d)(\d\d)$/, "$1-$2-$3"));
  const sinceMonday = (new Date(day).getUTCDay() + 6) % 7;
  return new Date(day + (7 - sinceMonday) * DAY).toISOString().slice(0, 10);
}

function seriesIn(extract: string): number {
  const { item_code, location_code, customer_code, channel_code } = COLUMNS;
  const keys = [item_code, location_code, customer_code, channel_code];
  return new Set(rowsOf(extract).map((row) => keys.map((key) => row[key]).join("|"))).size;
}

/** The API as the signed-in user calls it: with the token of the app's latest request. */
function apiOf(page: Page) {
  let authorization = "";
  page.on("request", (request) => {
    const sent = request.headers().authorization;
    if (sent !== undefined && new URL(request.url()).pathname.startsWith("/api/"))
      authorization = sent;
  });
  return {
    get: (path: string) => page.request.get(`/api/v1${path}`, { headers: { authorization } }),
    post: (path: string, data: object) =>
      page.request.post(`/api/v1${path}`, { headers: { authorization }, data }),
  };
}

/** Types a credential. Playwright's own error would quote it, and the log of a public repository is public. */
async function type(page: Page, field: "username" | "password" | "otp", value: string) {
  const input = page.locator(`#${field}`);
  await expect(input).toBeEditable();
  await input.fill(value).catch(() => {
    throw new Error(`the sign-in page's field "${field}" could not be filled`);
  });
}

test("a planner loads sales, forecasts them and downloads the forecast", async ({ page }) => {
  const { user, password, otpSecret } = account();
  const file = required("HORIZON_E2E_EXTRACT");
  const extract = await readFile(file, "utf8");
  const api = apiOf(page);
  const menu = page.getByRole("navigation", { name: texts["shell.mainNavigation"] });
  let uploadId = "";
  let snapshotId = "";
  let runId = "";

  await test.step("sign in with a password and a one-time code", async () => {
    await page.goto("/");
    // Keycloak's own page, in the language of the browser: its field ids are the same in all of them.
    await type(page, "username", user);
    await type(page, "password", password);
    await page.locator("#kc-login").click();
    await type(page, "otp", totp(otpSecret));
    await page.locator("#kc-login").click();
    await expect(page.getByRole("heading", { name: texts["home.title"] })).toBeVisible();
  });

  await test.step("send the extract", async () => {
    await menu.getByRole("link", { name: texts["data.nav"] }).click();
    await page.getByRole("link", { name: texts["data.browser.uploads"] }).click();
    await page.getByRole("link", { name: texts["data.uploads.new"] }).click();
    await page.getByLabel(texts["data.new.file"]).setInputFiles(file);
    await page.getByRole("button", { name: texts["data.new.action"] }).click();
    await expect(page.getByRole("heading", { name: basename(file) })).toBeVisible();
    uploadId = new URL(page.url()).pathname.split("/").at(-1) ?? "";
  });

  await test.step("say what each column is, and load the data", async () => {
    const choose = (label: string, value: string) =>
      page.getByLabel(starting(label)).selectOption(value);
    const dataset = page.getByLabel(texts["data.mapping.dataset"]);
    await expect(dataset).toBeVisible({ timeout: 60_000 }); // once the file is checked
    await dataset.selectOption("demand_history");
    for (const [name, column] of Object.entries(COLUMNS))
      await choose(texts[`data.column.${name as keyof typeof COLUMNS}`], `column:${column}`);
    await choose(texts["data.column.observation_state"], "constant");
    await choose(
      texts["data.mapping.constantFor"].replace("{column}", texts["data.column.observation_state"]),
      "observed",
    );
    await choose(texts["data.mapping.dateFormat"], "%Y%m%d");
    await choose(texts["data.mapping.bucket"], "week");
    await page.getByRole("button", { name: texts["data.mapping.action"] }).click();
    await expect(page.getByText(texts["data.status.committed"], { exact: true })).toBeVisible({
      timeout: 90_000,
    });
    await expect(page.getByRole("heading", { name: texts["data.report.title"] })).toBeVisible();
  });

  await test.step("see the loaded data", async () => {
    const seen = page.getByRole("link", { name: texts["data.report.browse"] });
    const address = (await seen.getAttribute("href")) ?? ""; // of this upload's data, not of an earlier one's
    expect(address).toContain("snapshot=");
    const rows = page.getByRole("group", { name: texts["data.browser.rows"] }).getByRole("row");
    await expect(async () => {
      await page.goto(address); // the data is prepared for this screen in the background
      await expect(rows.nth(1)).toBeVisible({ timeout: 5_000 });
      await expect(page.getByText(texts["data.browser.notListed"])).toBeHidden({ timeout: 1_000 });
    }).toPass({ timeout: 90_000 });
  });

  await test.step("forecast it (through the API until #425 gives it a screen)", async () => {
    const upload = (await (await api.get(`/uploads/${uploadId}`)).json()) as {
      batch: { id: string };
    };
    const batch = (await (await api.get(`/batches/${upload.batch.id}`)).json()) as {
      snapshot_id: string;
    };
    snapshotId = batch.snapshot_id;
    const started = await api.post("/forecast-runs", {
      snapshot_id: snapshotId,
      scope: "default",
      as_of: firstPeriod(extract),
      horizon: HORIZON,
      window: 104,
      backtest: BACKTEST,
    });
    expect(started.status(), await started.text()).toBe(202);
    runId = ((await started.json()) as { id: string }).id;
    await expect
      .poll(
        async () => {
          const answer = await api.get(`/forecast-runs/${runId}`);
          if (answer.status() === 404) return "not registered yet";
          const run = (await answer.json()) as { status: string; projected: boolean };
          if (run.status === "failed") throw new Error(`run ${runId} failed`);
          return run.status === "completed" && !run.projected ? "being loaded" : run.status;
        },
        { timeout: 180_000, intervals: [1_000], message: `run ${runId}` },
      )
      .toBe("completed");
  });

  await test.step("review the run", async () => {
    await menu.getByRole("link", { name: texts["review.navLabel"] }).click();
    await page.locator(`a[href="/forecast-runs/${runId}"]`).click();
    await expect(page.getByText(snapshotId)).toBeVisible();
    await expect(
      page.getByRole("row", { name: starting(texts["review.accuracy.model"]) }),
    ).toContainText("%");
    const series = page.getByRole("list", { name: texts["review.series.title"] });
    await series.getByRole("button").nth(1).click();
    await expect(page.getByTestId("series-chart").locator("svg")).toBeVisible();
  });

  await test.step("download the forecast", async () => {
    const download = page.waitForEvent("download", { timeout: 90_000 });
    await page.getByRole("button", { name: texts["review.export.action"] }).click();
    const rows = rowsOf(await readFile(await (await download).path(), "utf8")).filter(
      (row) => row.kind === "forecast", // each series' history comes first in the file
    );
    const periods = [...new Set(rows.map((row) => row.period_start))].sort();
    expect(periods).toHaveLength(HORIZON);
    expect(periods[0]).toBe(firstPeriod(extract));
    expect(rows).toHaveLength(seriesIn(extract) * HORIZON);
    expect(rows.filter((row) => !/^\d/.test(row.forecast ?? ""))).toEqual([]); // each has a quantity
  });
});
