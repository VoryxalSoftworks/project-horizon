/**
 * A planner changes a plan from Excel (issue #143): the pane's own pages, their sign-in, the API and the workers, with a
 * small stand-in for Excel (src/excel/standIn.ts) in place of Microsoft's script. What only a real Excel can say is in
 * docs/04-operations/excel-add-in.md.
 */
import { readFile } from "node:fs/promises";
import { stripTypeScriptTypes } from "node:module";

import { expect, test, type Page } from "@playwright/test";

import texts from "../src/i18n/pt-BR.json" with { type: "json" };

const OFFICE = "https://officeapis.public.onecdn.static.microsoft/**";
const NAME = "Plano do Excel";
const REASON = "Digitado no Excel";
/** The first number of the first row: under the titles of the table, after a code and a name. */
const CELL = "horizonWorkbook.sheets[horizonWorkbook.active].cells[3][2]";

async function standIn(): Promise<string> {
  const source = await readFile(new URL("../src/excel/standIn.ts", import.meta.url), "utf8");
  const script = stripTypeScriptTypes(source).replaceAll(/^export /gm, "");
  return `(() => { ${script}\ninstallStandIn(emptyWorkbook()); })();`;
}

/** `page`: signed in, by a planner whose forecast is published. */
export async function changeAPlanFromExcel(page: Page): Promise<void> {
  const menu = page.getByRole("navigation", { name: texts["shell.mainNavigation"] });
  let planAddress = "";

  await test.step("make a draft plan", async () => {
    await menu.getByRole("link", { name: texts["planning.title"] }).click();
    await page.getByRole("button", { name: texts["planning.new.title"] }).click();
    await page.getByLabel(texts["planning.plans.name"]).fill(NAME);
    await page.getByRole("button", { name: texts["planning.new.create"] }).click();
    await page.waitForURL(/\/plans\/[\da-f-]{36}/);
    planAddress = new URL(page.url()).pathname;
  });

  const context = page.context();
  const script = await standIn();
  await context.route(OFFICE, (route) =>
    route.fulfill({ contentType: "text/javascript", body: script }),
  );
  const pane = await context.newPage();

  await test.step("sign in through the dialog", async () => {
    await pane.goto("/excel/index.html");
    const opened = pane.waitForEvent("popup");
    await pane.getByRole("button", { name: texts["auth.signIn"] }).click();
    const dialog = await opened; // Keycloak knows this browser, and asks for nothing
    if (!dialog.isClosed()) await dialog.waitForEvent("close", { timeout: 30_000 });
    await expect(pane.getByRole("heading", { name: texts["excel.read.title"] })).toBeVisible();
  });

  await test.step("read the plan into a sheet", async () => {
    await pane
      .getByLabel(texts["excel.read.plan"])
      .selectOption(planAddress.split("/").at(-1) ?? "");
    await pane.getByRole("button", { name: texts["excel.read.do"] }).click();
    // The plan's numbers are prepared the first time that they are asked for.
    await expect(pane.getByRole("button", { name: texts["excel.sheet.review"] })).toBeEnabled({
      timeout: 120_000,
    });
  });

  await test.step("change a cell and send it", async () => {
    const before: unknown = await pane.evaluate(`${CELL}.value`);
    expect(typeof before).toBe("number");
    const value = Math.ceil(Number(before)) + 10;
    await pane.evaluate(`${CELL}.value = ${String(value)}`);
    await pane.getByRole("button", { name: texts["excel.sheet.review"] }).click();
    const send = pane.getByRole("button", { name: "Enviar 1 mudança" });
    await expect(send).toBeEnabled({ timeout: 60_000 });
    await pane.getByLabel(texts["excel.send.reason"]).fill(REASON);
    await send.click();
    await expect(pane.getByText(texts["excel.sheet.refreshed"])).toBeVisible({ timeout: 120_000 });
    expect(await pane.evaluate(`${CELL}.value`)).toBeCloseTo(value, 6);
    await pane.close();
  });

  await test.step("find the edit in the web app, with its author and reason", async () => {
    await page.goto(planAddress);
    const edit = page.getByRole("row").filter({ hasText: REASON });
    await expect(edit).toContainText(texts["planning.edits.applied"], { timeout: 60_000 });
    await expect(edit).toContainText(texts["planning.edits.you"]);
  });
}
