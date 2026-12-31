/** The purchase suggestions with the keyboard alone, and what a screen reader is told. `user-event` moves the focus and
 * presses controls as a browser does: a key does nothing on an element that is not a control. */
import { configure, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { Session } from "../auth/session";
import { FakePurchases, refusal, suggestion } from "../features/inventory/purchaseFixtures";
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
  vi.restoreAllMocks();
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

  it("changes a quantity, releases and downloads with the keyboard alone", async () => {
    const saved: string[] = [];
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      saved.push(this.download);
    });
    URL.createObjectURL = () => "blob:test";
    URL.revokeObjectURL = vi.fn();
    const user = open();
    const answer = shop.answer();
    fakeProvider().api = (request) =>
      request.url.endsWith("/exports/e1/download") ? new Response("PK") : answer(request);
    await listed(3);
    await tabTo(user, "Mudar a quantidade: item P1, local L1");
    await user.keyboard("{Enter}");
    const field = await screen.findByLabelText(ptBR["purchases.column.quantity"]);
    await waitFor(() => {
      expect(field).toHaveFocus();
    });
    await user.keyboard("{Control>}a{/Control}120{Enter}");
    const changed = await screen.findByText(ptBR["purchases.done.quantity"]);
    expect(shop.rows[0]?.quantity).toBe(120);
    await waitFor(() => {
      expect(changed).toHaveFocus();
    });

    await tabTo(user, box("P1"));
    await user.keyboard(" ");
    await tabTo(user, ptBR["purchases.accept"], true);
    await user.keyboard("{Enter}");
    await screen.findByText("1 sugestão aceita.");
    await tabTo(user, ptBR["purchases.list.accepted"], true);
    await user.keyboard("{Enter}");
    await listed(1);
    await tabTo(user, ptBR["purchases.releaseAll"]);
    await user.keyboard("{Enter}");
    await screen.findByRole("dialog");
    await tabTo(user, "Confirmar: Liberar todas as aceitas");
    await user.keyboard("{Enter}");
    const released = await screen.findByText(/^Liberação feita com 1 linha\./);
    await waitFor(() => {
      expect(released).toHaveFocus();
    });

    await tabTo(user, ptBR["purchases.releases.download"]);
    const button = document.activeElement;
    shop.next = Response.json(
      { id: "e1", kind: "release", release_id: "release-1", format: "csv", status: "ready" },
      { status: 202 },
    );
    await user.keyboard("{Enter}");
    await waitFor(() => {
      expect(saved).toEqual(["release-release-1.csv"]);
    });
    expect(button).toHaveFocus();
  });

  it("turns automatic calculations off and on with the keyboard alone", async () => {
    const user = open();
    await screen.findByText(ptBR["purchases.automatic.on"]);
    await tabTo(user, ptBR["purchases.automatic.turnOff"]);
    const button = document.activeElement;
    const answer = shop.hold();
    await user.keyboard("{Enter}");
    await user.keyboard("{Enter}"); // while one is sent
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveFocus();
    answer();
    await screen.findByText(ptBR["purchases.automatic.turnedOff"]);
    expect(shop.sent).toHaveLength(1);
    expect(button).toHaveFocus();
    expect(button).toHaveTextContent(ptBR["purchases.automatic.turnOn"]);
    await user.keyboard(" ");
    await screen.findByText(ptBR["purchases.automatic.turnedOn"]);
    expect(shop.automatic).toBe(true);
    expect(button).toHaveFocus();
  });

  it("announces a change of the setting and a refusal", async () => {
    const user = open();
    const told = () => screen.getAllByRole("status").map((one) => one.textContent);
    await user.click(
      await screen.findByRole("button", { name: ptBR["purchases.automatic.turnOff"] }),
    );
    await waitFor(() => {
      expect(told()).toContain(ptBR["purchases.automatic.turnedOff"]);
    });
    shop.next = refusal(403, "forbidden");
    await user.click(screen.getByRole("button", { name: ptBR["purchases.automatic.turnOn"] }));
    await waitFor(() => {
      expect(told()).toContain(`A mudança não foi feita. ${ptBR["purchases.error.forbidden"]}`);
    });
  });

  it("keeps the focus in the section when the setting is not known after a refusal", async () => {
    const user = open();
    await screen.findByText(ptBR["purchases.automatic.on"]);
    await tabTo(user, ptBR["purchases.automatic.turnOff"]);
    shop.next = refusal(403, "forbidden");
    shop.settingsRefused = refusal(429, "rate_limited");
    await user.keyboard("{Enter}");
    const notKnown = await screen.findByText(ptBR["purchases.automatic.notKnown"]);
    expect(notKnown.closest("[role=status]")).not.toBeNull();
    await waitFor(() => {
      expect(
        screen.getByRole("heading", { name: ptBR["purchases.automatic.title"] }),
      ).toHaveFocus();
    });
    expect(await axeViolations()).toEqual([]);
  });

  it("reaches the list of what changed with the Tab key", async () => {
    const user = open();
    await listed(3);
    await user.click(screen.getByRole("checkbox", { name: box("P1") }));
    shop.elsewhere("P1", { quantity: 120 });
    await user.click(screen.getByRole("button", { name: ptBR["purchases.accept"] }));
    const changes = await screen.findByRole("group", { name: ptBR["purchases.changed.title"] });
    await waitFor(() => {
      expect(screen.getByText(/^Nada foi gravado/).closest("[role=status]")).toHaveFocus();
    });
    await user.tab();
    expect(changes).toHaveFocus();
    expect(changes).toHaveTextContent("Item P1, local L1 A quantidade agora é 120; era 96.");
  });

  it("names the table of releases", async () => {
    shop.releases = [
      { id: "r1", created_at: "2026-12-27T10:00:00Z", created_by: "user-2", lines: 1 },
    ];
    open("/purchases/releases");
    expect(
      await screen.findByRole("table", { name: ptBR["purchases.releases.title"] }),
    ).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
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
    await screen.findByText(ptBR["purchases.automatic.on"]);
    expect(await axeViolations()).toEqual([]);
    await user.click(screen.getByRole("button", { name: ptBR["purchases.automatic.turnOff"] }));
    await screen.findByText(ptBR["purchases.automatic.turnedOff"]);
    expect(await axeViolations()).toEqual([]);
    shop.next = refusal(403, "forbidden");
    await user.click(screen.getByRole("button", { name: ptBR["purchases.automatic.turnOn"] }));
    await screen.findByText(/^A mudança não foi feita/);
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
