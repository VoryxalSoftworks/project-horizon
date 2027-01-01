/**
 * A supplier's person in a browser, with the keyboard alone (issue #611): from the first sign-in, which sets the second
 * factor up, to the last page of a forecast, in each of the three languages. Nothing here presses a mouse button: the
 * test gets to each control with Tab, as a person does, and fails when Tab does not.
 */
import { totp } from "@horizon/web-kit/testing/totp";
import { expect, test, type Locator, type Page } from "@playwright/test";
import axe from "axe-core";

import en from "../src/i18n/en.json" with { type: "json" };
import es419 from "../src/i18n/es-419.json" with { type: "json" };
import ptBR from "../src/i18n/pt-BR.json" with { type: "json" };
import { ISSUER } from "./environment.ts";
import { invite, type World } from "./people.ts";

const LANGUAGES = [
  { locale: "pt-BR", texts: ptBR },
  { locale: "en", texts: en },
  { locale: "es-419", texts: es419 },
];
/** More controls than any page here has. */
const MOST_TABS = 40;

let world: World | undefined;

test.beforeAll(async () => {
  world = await invite(LANGUAGES.length);
});

test.afterAll(async () => {
  await world?.remove(); // without one, `invite` failed and says why
});

/** Goes to a control with Tab, from wherever the focus is. */
async function tabTo(page: Page, control: Locator): Promise<void> {
  await expect(control).toBeVisible();
  for (let presses = 0; presses <= MOST_TABS; presses++) {
    if (await control.evaluate((element) => element === document.activeElement)) return;
    await page.keyboard.press("Tab");
  }
  throw new Error(`the keyboard does not reach ${control.toString()}`);
}

async function press(page: Page, control: Locator): Promise<void> {
  await tabTo(page, control);
  await page.keyboard.press("Enter");
}

/** Keycloak's own pages: their field ids are the same in every language. */
async function typeIn(page: Page, id: string, value: string): Promise<void> {
  await tabTo(page, page.locator(`#${id}`));
  await page.keyboard.type(value);
}

async function typePassword(page: Page, person: { email: string; password: string }) {
  await expect(page).toHaveURL((url) => url.href.startsWith(ISSUER));
  await typeIn(page, "username", person.email);
  await typeIn(page, "password", person.password);
  await page.keyboard.press("Enter");
}

/** axe's WCAG 2.2 A and AA rules, contrast too, which the unit tests have no colours for. */
async function accessible(page: Page): Promise<void> {
  await page.evaluate(axe.source);
  const found = await page.evaluate(async () => {
    const { axe: here } = window as unknown as { axe: typeof axe };
    const tags = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"];
    const { violations } = await here.run(document, { runOnly: { type: "tag", values: tags } });
    return violations.map((one) => `${one.id}: ${one.nodes.map((node) => node.html).join(", ")}`);
  });
  expect(found).toEqual([]);
}

for (const [index, { locale, texts }] of LANGUAGES.entries())
  test.describe(locale, () => {
    test.use({ locale });

    test("a supplier's person signs in and reads a forecast to its end, with the keyboard", async ({
      page,
      browser,
    }) => {
      const person = world?.people[index];
      if (world === undefined || person === undefined) throw new Error("nobody was invited");
      const { customer, lines } = world;
      const { sent } = person;
      const refused: string[] = [];
      page.on("console", (message) => {
        if (message.text().includes("Content Security Policy")) refused.push(message.text());
      });
      const number = new Intl.NumberFormat(locale, { maximumFractionDigits: 3 });
      const shown = (first: number, last: number) =>
        texts["lines.shown"]
          .replace("{first}", number.format(first))
          .replace("{last}", number.format(last))
          .replace("{all}", number.format(lines));
      const customers = page.getByRole("heading", { name: texts["customers.title"] });
      const notAnOrder = page.getByText(texts.notAnOrder);
      const accept = page.getByRole("button", {
        name: texts["invitation.accept"].replace("{customer}", customer),
      });
      let secret = "";
      let used = "";

      await test.step("the first sign-in sets the second factor up, before any token", async () => {
        await page.goto("/");
        await typePassword(page, person);
        await press(page, page.locator("#mode-manual"));
        secret = (await page.locator("#kc-totp-secret-key").innerText()).replace(/\s/g, "");
        used = totp(secret);
        await typeIn(page, "totp", used);
        await typeIn(page, "userLabel", "synthetic");
        await page.keyboard.press("Enter");
        await expect(customers).toBeVisible();
      });

      await test.step("the password alone gives no token from then on", async () => {
        const thief = await browser.newContext({ locale });
        const other = await thief.newPage();
        const tokens: string[] = [];
        other.on("request", (request) => {
          if (request.url().endsWith("/token")) tokens.push(request.url());
        });
        await other.goto("/");
        await typePassword(other, person);
        await expect(other.locator("#otp")).toBeVisible();
        expect(tokens).toEqual([]);
        await thief.close();
      });

      await test.step("accept the customer's invitation", async () => {
        await expect(accept).toBeVisible();
        await expect(notAnOrder).toBeVisible();
        await accessible(page);
        await press(page, accept);
        await expect(page.getByRole("heading", { name: customer })).toBeVisible();
      });

      await test.step("the customer's page has what was sent to this supplier, and to no other", async () => {
        const links = page.getByRole("main").getByRole("listitem").getByRole("link");
        await expect(links).toHaveText([sent.forecast]);
        await expect(notAnOrder).toBeVisible();
        await accessible(page);
        await press(page, links);
      });

      await test.step("scroll the table to its last period, with the item in view", async () => {
        const table = page.getByRole("region", { name: sent.forecast });
        await expect(page.getByRole("status")).toHaveText(shown(1, 200));
        await expect(notAnOrder).toBeVisible();
        await accessible(page);
        await tabTo(page, table);
        const last = page.getByRole("columnheader").last();
        await expect(last).not.toBeInViewport();
        for (let presses = 0; presses < 60; presses++) await page.keyboard.press("ArrowRight");
        await expect(last).toBeInViewport();
        await expect(page.getByRole("rowheader").first()).toBeInViewport();
      });

      await test.step("read on to the last page", async () => {
        const next = page.getByRole("button", { name: texts["lines.next"] });
        await press(page, next);
        await expect(page.getByRole("status")).toHaveText(shown(201, 400));
        await expect(next).toBeFocused();
        await page.keyboard.press("Enter");
        await expect(page.getByRole("status")).toHaveText(shown(401, lines));
        await expect(next).toBeFocused();
        const row = page.getByRole("row").last();
        await expect(row.getByRole("rowheader")).toContainText(`${sent.item}-${String(lines)}`);
        // portal_tenant.py: (line * 10 + period) / 4
        await expect(row.getByRole("cell").last()).toHaveText(number.format((lines * 10 + 12) / 4));
        await accessible(page);
      });

      await test.step("sign out, and in again with a code", async () => {
        await press(page, page.getByRole("button", { name: texts["auth.signOut"] }));
        await expect(
          page.getByRole("heading", { name: texts["auth.signedOut.title"] }),
        ).toBeVisible();
        await expect(notAnOrder).toBeVisible();
        await accessible(page);
        await press(page, page.getByRole("button", { name: texts["auth.signIn"] }));
        await typePassword(page, person);
        // A code works once. The realm takes the one of the next half minute too.
        const now = totp(secret);
        await typeIn(page, "otp", now === used ? totp(secret, Date.now() + 30_000) : now);
        await page.keyboard.press("Enter");
        await expect(customers).toBeVisible();
        await expect(page.getByRole("link", { name: customer })).toBeVisible();
        await expect(accept).toBeHidden(); // it stays accepted
        await accessible(page);
      });

      expect(refused).toEqual([]);
    });
  });
