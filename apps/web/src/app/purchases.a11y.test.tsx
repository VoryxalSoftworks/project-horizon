/** The purchase suggestions with the keyboard alone, and what a screen reader is told. `user-event` moves the focus and
 * presses controls as a browser does: a key does nothing on an element that is not a control. */
import { configure, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { Session } from "../auth/session";
import { FakePurchases, suggestion } from "../features/inventory/purchaseFixtures";
import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { openApp } from "../test/app";
import { axeViolations } from "../test/axe";
import { ptBR } from "../test/intl";
import { fakeProvider } from "../test/provider";

// Each key and each look at the page takes a while where the PC is busy.
configure({ asyncUtilTimeout: 5000 });
const LONG = { timeout: 30_000 };

let session: Session;
let shop: FakePurchases;

function open(path = "/purchases") {
  fakeProvider().api = shop.answer();
  openApp(path, session);
  return userEvent.setup();
}

const nameOf = (element: Element | null) =>
  element?.getAttribute("aria-label") ?? element?.textContent ?? "";
type User = ReturnType<typeof userEvent.setup>;

/** Tab until the focus is on the control of this name; it fails when there is none in reach. */
async function tabTo(user: User, name: string, back = false) {
  for (let stop = 0; stop < 60; stop += 1) {
    await user.tab({ shift: back });
    if (nameOf(document.activeElement) === name) return;
  }
  throw new Error(`the Tab key does not reach "${name}"`);
}

const box = (item: string) => `Escolher: item ${item}, local L1`;
const listed = (count: number) =>
  waitFor(() => {
    expect(screen.getAllByRole("rowheader")).toHaveLength(count);
  });

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  session = new Session();
  shop = new FakePurchases();
  shop.rows = ["P1", "P2", "P3"].map((item_code) => suggestion({ item_code }));
});

afterEach(() => {
  session.close();
  localStorage.clear();
});

describe("the purchase suggestions without a mouse or a screen", LONG, () => {
  it("chooses, rejects and takes back with the keyboard alone", async () => {
    const user = open();
    await listed(3);
    await tabTo(user, box("P1"));
    await user.keyboard(" ");
    await tabTo(user, box("P3"));
    await user.keyboard(" ");
    await tabTo(user, ptBR["purchases.reject"], true);
    await user.keyboard("{Enter}");
    await screen.findByRole("dialog", { name: "Rejeitar 2 sugestões" });
    await user.keyboard("{Escape}"); // changed their mind: nothing is sent, and the place is kept
    await waitFor(() => {
      expect(screen.getByRole("button", { name: ptBR["purchases.reject"] })).toHaveFocus();
    });
    expect(shop.sent).toEqual([]);

    await user.keyboard("{Enter}");
    await screen.findByRole("dialog");
    while (document.activeElement?.tagName !== "SELECT") await user.tab();
    await user.selectOptions(document.activeElement, "budget");
    await tabTo(user, "Confirmar: Rejeitar");
    await user.keyboard("{Enter}");
    await screen.findByText("2 sugestões rejeitadas.");
    expect(shop.rows.map(({ state }) => state)).toEqual(["rejected", "proposed", "rejected"]);

    await tabTo(user, ptBR["purchases.list.rejected"], true);
    await user.keyboard(" ");
    await listed(2);
    await tabTo(user, "Escolher todas as mostradas, até 500");
    await user.keyboard(" ");
    await tabTo(user, ptBR["purchases.reopen"], true);
    await user.keyboard("{Enter}");
    await screen.findByText(/^2 decisões desfeitas\./);
    expect(shop.rows.map(({ state }) => state)).toEqual(["proposed", "proposed", "proposed"]);
  });

  it("puts the focus on the result when the rows it was on are gone", async () => {
    const user = open();
    await listed(3);
    const result = () => screen.getByText(/sugest(ão|ões) (aceita|rejeitada)s?\.$/);
    await user.click(screen.getByRole("checkbox", { name: box("P1") }));
    await user.click(screen.getByRole("button", { name: ptBR["purchases.accept"] }));
    await waitFor(() => {
      expect(result()).toHaveFocus();
    });
    await user.click(screen.getByRole("checkbox", { name: box("P2") }));
    await user.click(screen.getByRole("button", { name: ptBR["purchases.reject"] }));
    await user.selectOptions(await screen.findByLabelText(ptBR["purchases.reason"]), "other");
    await user.click(screen.getByRole("button", { name: "Confirmar: Rejeitar" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    await waitFor(() => {
      expect(result()).toHaveTextContent("1 sugestão rejeitada.");
      expect(result()).toHaveFocus();
    });
  });

  it("announces how many are chosen and what a decision did", async () => {
    const user = open();
    await listed(3);
    const told = () => screen.getAllByRole("status").map((one) => one.textContent);
    expect(told()).toContain("Nenhuma escolhida");
    await user.click(screen.getByRole("checkbox", { name: box("P1") }));
    expect(told()).toContain("1 escolhida");
    expect(screen.getByRole("checkbox", { name: /^Escolher todas/ })).toBePartiallyChecked();
    shop.elsewhere("P1", { quantity: 120 });
    await user.click(screen.getByRole("button", { name: ptBR["purchases.accept"] }));
    await waitFor(() => {
      expect(told()).toContain(
        "Nada foi gravado: 1 sugestão mudou desde que você leu a lista. As outras continuam escolhidas.",
      );
    });
  });

  it("names each checkbox and button by its item and location", async () => {
    open();
    await listed(3);
    const main = screen.getByRole("main");
    const names = [...main.querySelectorAll("tbody input, tbody button")].map(nameOf);
    expect(names).toEqual(
      ["P1", "P2", "P3"].flatMap((item) =>
        ["Escolher", "Detalhes", "Mudar a quantidade"].map(
          (action) => `${action}: item ${item}, local L1`,
        ),
      ),
    );
  });

  it("has no axe violations", async () => {
    const user = open();
    await listed(3);
    await user.click(screen.getByRole("button", { name: "Detalhes: item P1, local L1" }));
    expect(await axeViolations()).toEqual([]);

    await user.click(screen.getByRole("button", { name: "Mudar a quantidade: item P1, local L1" }));
    const field = await screen.findByLabelText(ptBR["purchases.column.quantity"]);
    expect(field).toHaveFocus();
    await user.clear(field);
    await user.keyboard("{Enter}"); // refused here: not a number
    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(await axeViolations()).toEqual([]);
    await user.keyboard("{Escape}");

    await user.click(screen.getByRole("checkbox", { name: /^Escolher todas/ }));
    await user.click(screen.getByRole("button", { name: ptBR["purchases.reject"] }));
    await screen.findByRole("dialog");
    expect(await axeViolations()).toEqual([]);
    await user.keyboard("{Escape}");

    shop.elsewhere("P1", { state: "accepted", decided_by: "user-2" });
    await user.click(screen.getByRole("button", { name: ptBR["purchases.accept"] }));
    await screen.findByRole("region", { name: ptBR["purchases.changed.title"] });
    expect(await axeViolations()).toEqual([]);

    await user.click(screen.getByRole("button", { name: ptBR["purchases.list.accepted"] }));
    await listed(1);
    expect(await axeViolations()).toEqual([]);
    await user.click(screen.getByRole("button", { name: ptBR["purchases.releaseAll"] }));
    await screen.findByRole("dialog");
    expect(await axeViolations()).toEqual([]);
  });
});
