/**
 * A platform admin in a browser (issue #548): the first sign-in registers a security key, the next one asks for it, and
 * the console finds a tenant and changes its plan. Where a provisioner runs, it also asks for a tenant and sees it become
 * active (issue #589). The key is Chromium's virtual one: it goes through the same browser
 * API and the same Keycloak flow as a physical key, and proves nothing about the hardware of one.
 */
import { randomInt } from "node:crypto";

import { expect, test, type Page } from "@playwright/test";

import texts from "../src/i18n/pt-BR.json" with { type: "json" };
import { ISSUER, NEW_TENANT, TENANT } from "./environment.ts";
import { platformAdmin, type Person } from "./person.ts";

let person: Person;

test.beforeAll(async () => {
  person = await platformAdmin();
});

test.afterAll(async () => {
  await person.remove();
});

/** Gives the page a security key that checks who holds it, and whose button is always pressed. */
async function plugInKey(page: Page): Promise<void> {
  const devtools = await page.context().newCDPSession(page);
  await devtools.send("WebAuthn.enable");
  await devtools.send("WebAuthn.addVirtualAuthenticator", {
    options: {
      protocol: "ctap2",
      transport: "usb",
      hasUserVerification: true,
      isUserVerified: true,
      automaticPresenceSimulation: true,
    },
  });
}

/** Keycloak's own page: its field ids are the same in every language. */
async function typePassword(page: Page): Promise<void> {
  await expect(page).toHaveURL((url) => url.href.startsWith(ISSUER));
  await page.locator("#username").fill(person.email);
  await page.locator("#password").fill(person.password);
  await page.locator("#kc-login").click();
}

/** Presses the button of Keycloak's page that asks for the key, once the script behind it is there. */
async function useKey(page: Page, id: "registerWebAuthn" | "authenticateWebAuthnButton") {
  await expect(page.locator(`#${id}`)).toBeVisible();
  await page.waitForLoadState("load");
  await page.locator(`#${id}`).click();
}

const button = (page: Page, id: keyof typeof texts) =>
  page.getByRole("button", { name: texts[id] });
const field = (page: Page, id: keyof typeof texts) => page.getByLabel(texts[id], { exact: true });
const tenants = (page: Page) => page.getByRole("heading", { name: texts["tenants.title"] });

/** Opens the change of the tenant's plan and compares it with one of `seats` planner seats. */
async function reviewSeats(page: Page, seats: number): Promise<void> {
  await button(page, "change.open").click();
  await field(page, "change.field.plan").selectOption("profissional");
  await field(page, "change.field.planner_seats").fill(String(seats));
  await button(page, "change.review").click();
  await expect(button(page, "change.confirm")).toBeVisible();
}

test("a platform admin signs in with a security key and changes a tenant's plan", async ({
  page,
  browser,
}) => {
  const refused: string[] = [];
  page.on("console", (message) => {
    if (message.text().includes("Content Security Policy")) refused.push(message.text());
  });
  page.on("dialog", (dialog) => void dialog.accept("synthetic")); // Keycloak asks for the new key's name
  await plugInKey(page);

  await test.step("the first sign-in registers the key, before any token", async () => {
    await page.goto(`/tenants?slug=${TENANT}`);
    await typePassword(page);
    await expect(page).toHaveURL(/execution=webauthn-register/);
    await useKey(page, "registerWebAuthn");
    await expect(tenants(page)).toBeVisible();
    await expect(page).toHaveURL(new RegExp(`/tenants\\?slug=${TENANT}$`));
  });

  await test.step("the password alone gives no token once there is a key", async () => {
    const thief = await browser.newContext();
    const other = await thief.newPage();
    const tokens: string[] = [];
    other.on("request", (request) => {
      if (request.url().endsWith("/token")) tokens.push(request.url());
    });
    await other.goto("/");
    await typePassword(other);
    await expect(other.locator("#authenticateWebAuthnButton")).toBeVisible();
    await expect(other).toHaveURL((url) => url.href.startsWith(ISSUER));
    expect(tokens).toEqual([]);
    await thief.close();
  });

  await test.step("the next sign-in asks for the key", async () => {
    await button(page, "auth.signOut").click();
    await expect(page.getByRole("heading", { name: texts["auth.signedOut.title"] })).toBeVisible();
    await button(page, "auth.signIn").click();
    await typePassword(page);
    await useKey(page, "authenticateWebAuthnButton");
    await expect(tenants(page)).toBeVisible();
  });

  await test.step("find a tenant, and see its plan and usage", async () => {
    await field(page, "tenants.searchLabel").fill(TENANT);
    await button(page, "tenants.search").click();
    await page.getByRole("link", { name: TENANT, exact: true }).click();
    await expect(page.getByRole("region", { name: texts["plan.title"] })).toBeVisible();
    await expect(page.getByRole("rowheader", { name: texts["meter.active_series"] })).toBeVisible();
  });

  const [first, second] = [randomInt(100, 1000), randomInt(1000, 10_000)];
  const late = await page.context().newPage(); // the same person, or another one, in a second window
  await test.step("change the plan while another window is deciding", async () => {
    await late.goto(page.url());
    await reviewSeats(late, second);
    await reviewSeats(page, first);
    await button(page, "change.confirm").click();
    await expect(page.getByText(texts["change.done"])).toBeVisible();
    await expect(page.getByText(`${String(first)} (próprio do cliente)`)).toBeVisible();
  });

  await test.step("the other window is shown that change, and overwrites nothing by itself", async () => {
    await button(late, "change.confirm").click();
    await expect(late.getByRole("alert")).toHaveText(texts["change.error.conflict"]);
    await expect(
      late.getByRole("form").getByText(`${String(first)} (próprio do cliente)`),
    ).toBeVisible();
    await page.reload(); // Keycloak's session answers without the password
    await expect(page.getByText(`${String(first)} (próprio do cliente)`)).toBeVisible();
    await button(late, "change.confirm").click();
    await expect(late.getByText(texts["change.done"])).toBeVisible();
  });

  const slug = NEW_TENANT;
  if (slug !== undefined)
    await test.step("ask for a new tenant, and see it become active", async () => {
      await page.getByRole("link", { name: texts["app.productName"] }).click();
      await page.getByRole("link", { name: texts["tenantRequests.new"] }).click();
      await field(page, "tenants.name").fill("Synthetic Foods");
      await field(page, "tenants.slug").fill(slug);
      await button(page, "tenantRequests.review").click();
      await button(page, "tenantRequests.confirm").click();
      // The provisioner looks every 5 seconds, the scheduler that starts part of the work every 30, and the page every 3.
      await expect(page.getByText(texts["tenantRequests.now.done"])).toBeVisible({
        timeout: 90_000,
      });
      await page.getByRole("link", { name: texts["tenantRequests.openTenant"] }).click();
      await expect(page.getByRole("region", { name: texts["plan.title"] })).toBeVisible();
      await expect(page.getByText(slug)).toBeVisible();
    });

  expect(refused).toEqual([]);
});
