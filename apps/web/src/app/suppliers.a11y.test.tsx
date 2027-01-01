/** The suppliers' screens with the keyboard alone, and what axe finds on each of them. */
import { Session } from "@horizon/web-kit/session";
import { axeViolations, fakeProvider } from "@horizon/web-kit/testing";
import { configure, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import {
  ADMIN,
  copy,
  FakeSuppliers,
  OPEN,
  plan,
  share,
  supplier,
} from "../features/suppliers/supplierFixtures";
import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { openApp } from "../test/app";
import { ptBR } from "../test/intl";

configure({ asyncUtilTimeout: 5000 }); // the PC may be busy
const LONG = { timeout: 30_000 };
const ONE = "/suppliers/s1/forecasts/c1";

let session: Session;
let shop: FakeSuppliers;

function open(path: string) {
  fakeProvider().api = shop.answer(ADMIN);
  openApp(path, session);
}

function nameOf(element: Element | null): string {
  const label = element instanceof HTMLInputElement ? element.labels?.[0]?.textContent : undefined;
  return element?.getAttribute("aria-label") ?? label ?? element?.textContent ?? "";
}

type User = ReturnType<typeof userEvent.setup>;

/** Tab until the focus is on the control of this name; it fails when there is none in reach. */
async function tabTo(user: User, name: string) {
  for (let stop = 0; stop < 80; stop += 1) {
    await user.tab();
    if (nameOf(document.activeElement) === name) return;
  }
  throw new Error(`the Tab key does not reach "${name}"`);
}

const button = (name: string | RegExp) => screen.findByRole("button", { name });

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  session = new Session();
  shop = new FakeSuppliers();
});

afterEach(() => {
  session.close();
  localStorage.clear();
});

describe("the suppliers without a mouse", LONG, () => {
  it("goes from the supplier through the preview and the confirmation to a sent forecast", async () => {
    const user = userEvent.setup();
    open("/suppliers/s1");
    await button("Preparar nova previsão de Garrafas");
    await tabTo(user, "Preparar nova previsão de Garrafas");
    await user.keyboard("{Enter}");

    await screen.findByText(/^Isto é o que Embalagens Aurora verá/);
    const table = await screen.findByRole("table", { name: /^Garrafas: demanda esperada/ });
    expect(within(table).getAllByRole("columnheader").length).toBeGreaterThan(3);
    await tabTo(user, "Enviar a Embalagens Aurora");
    await user.keyboard("{Enter}");

    const question = await screen.findByRole("dialog", { name: "Enviar esta previsão?" });
    expect(question).toContainElement(document.activeElement as HTMLElement);
    await user.keyboard("{Escape}");
    expect(shop.sent).toHaveLength(1); // the preparing: nothing was sent
    await button("Enviar a Embalagens Aurora");
    await user.keyboard("{Enter}"); // the focus came back to the button
    await screen.findByRole("dialog");
    await tabTo(user, "Enviar previsão");
    await user.keyboard("{Enter}");
    expect(await screen.findByText(/^Previsão enviada\./)).toHaveFocus();
    expect(shop.copies[0]?.status).toBe("open");
  });

  it("sends to several", async () => {
    const user = userEvent.setup();
    shop.suppliers.push(supplier({ id: "s2", code: "F-20", name: "Vidros Sul" }));
    shop.shares.push(share({ id: "h2", supplier_id: "s2", name: "Potes" }));
    open("/suppliers/send");
    await button("Marcar as 2 primeiras");
    await tabTo(user, "Marcar as 2 primeiras");
    await user.keyboard("{Enter}");
    await tabTo(user, "Preparar 2 previsões");
    await user.keyboard("{Enter}");
    await screen.findByText(ptBR["suppliers.many.ready"]);
    await tabTo(user, "Conferir Potes de Vidros Sul");
    await user.keyboard("{Enter}");
    await screen.findByRole("table", { name: /^Potes: demanda/ });
    await tabTo(user, "Enviar 2 previsões");
    await user.keyboard("{Enter}");
    await screen.findByRole("dialog");
    await tabTo(user, "Enviar 2 previsões");
    await user.keyboard("{Enter}");
    expect(await screen.findByText(/^2 previsões enviadas\./)).toHaveFocus();
  });
});

describe("axe", LONG, () => {
  const MANY = "/suppliers/send";
  const cases: [string, string, () => Promise<unknown>, (() => Promise<unknown>)?][] = [
    ["the list, with its form", "/suppliers", () => button(ptBR["suppliers.new"])],
    [
      "a supplier, with an invitation",
      "/suppliers/s1",
      () => button(ptBR["suppliers.people.invite"]),
    ],
    ["a supplier, with its names", "/suppliers/s1", () => button(ptBR["suppliers.change"])],
    ["the end of a supplier", "/suppliers/s1", () => button(ptBR["suppliers.end"])],
    ["the end of an access", "/suppliers/s1", () => button(/^Encerrar o acesso de/)],
    ["what is shared", "/suppliers/s1/shares/h1", () => button(ptBR["suppliers.save"])],
    [
      "something new to share, with what is wrong",
      "/suppliers/s1/shares/new",
      () => button(ptBR["suppliers.save"]),
    ],
    ["the confirmation", ONE, () => button("Enviar a Embalagens Aurora")],
    ["the choice of several", MANY, () => button("Marcar a única")],
    [
      "several prepared",
      MANY,
      () => button("Marcar a única"),
      async () => {
        await userEvent.click(await button("Preparar 1 previsão"));
        await userEvent.click(await button(/^Conferir Garrafas/));
        await screen.findByRole("table", { name: /^Garrafas: demanda/ });
      },
    ],
  ];

  it.each(cases)("finds nothing on %s", async (_, path, opener, more) => {
    shop.copies = [copy(), copy({ id: "c0", ...OPEN })];
    open(path);
    await userEvent.click((await opener()) as HTMLElement);
    await more?.();
    expect(await axeViolations()).toEqual([]);
  });

  it.each([
    ["that waits", copy()],
    ["in the portal", copy({ ...OPEN, openings: 1, first_opened_at: "2026-12-29T12:00:00Z" })],
    ["with what the plan lacks", copy({ missing: ["A-2"], missing_locations: ["L9"] })],
    ["out of date", copy({ share_revision: 0 })],
    ["withdrawn", copy({ status: "withdrawn" })],
  ])("finds nothing on a forecast %s", async (_, one) => {
    shop.copies = [one];
    shop.plans.push(plan({ id: "v0", published_at: "2026-11-01T12:00:00Z" }));
    open(ONE);
    await screen.findByRole("table");
    expect(await axeViolations()).toEqual([]);
  });
});
