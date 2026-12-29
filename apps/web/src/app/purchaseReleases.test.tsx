/** The releases of purchases to the ERP inside the app, against a synthetic API. */
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { Session } from "../auth/session";
import { FakePurchases, refusal, suggestion } from "../features/inventory/purchaseFixtures";
import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { openApp } from "../test/app";
import { axeViolations } from "../test/axe";
import { ptBR } from "../test/intl";
import { fakeProvider } from "../test/provider";

let session: Session;
let shop: FakePurchases;

function open(path: string) {
  fakeProvider().api = shop.answer();
  return openApp(path, session);
}

const press = (name: string | RegExp) => {
  fireEvent.click(screen.getByRole("button", { name }));
};
const box = (item: string) =>
  screen.findByRole("checkbox", { name: `Escolher: item ${item}, local L1` });
const confirm = "Confirmar: Liberar as escolhidas";
const confirmAll = "Confirmar: Liberar todas as aceitas";
const accepted = (item_code: string) => suggestion({ item_code, state: "accepted", revision: 2 });

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  session = new Session();
  shop = new FakePurchases();
  shop.rows = [accepted("P1"), accepted("P2"), accepted("P3")];
});

afterEach(() => {
  session.close();
  localStorage.clear();
  vi.restoreAllMocks();
});

describe("a release of purchases", () => {
  it("releases the chosen ones once, also when the answer is lost", async () => {
    open("/purchases?state=accepted");
    fireEvent.click(await box("P1"));
    fireEvent.click(await box("P2"));
    press(ptBR["purchases.release"]);
    const dialog = await screen.findByRole("dialog", { name: ptBR["purchases.release.title"] });
    expect(dialog).toHaveAccessibleDescription(
      "2 sugestões aceitas saem da lista e vão para uma liberação. Isso não pode ser desfeito.",
    );
    expect(shop.sent).toEqual([]);
    shop.next = "lost";
    press(confirm);
    await screen.findByText(ptBR["purchases.release.lost"]);
    press(confirm);
    await screen.findByText(/^Liberação feita com 2 linhas\./);
    expect(shop.releases).toHaveLength(1);
    expect(shop.sent.map(({ body }) => body)).toEqual(
      Array(2).fill({
        recommendations: [
          { id: "id-P1", revision: 2 },
          { id: "id-P2", revision: 2 },
        ],
      }),
    );
    const [first, second] = shop.sent.map(({ key }) => key);
    expect(first).not.toBeNull();
    expect(second).toBe(first);
    await waitFor(() => {
      expect(screen.getAllByRole("rowheader").map((one) => one.textContent)).toEqual(["P3"]);
    });
  });

  it("releases all that are accepted after a confirmation", async () => {
    open("/purchases?state=accepted");
    await box("P1");
    press(ptBR["purchases.releaseAll"]);
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveAccessibleDescription(ptBR["purchases.release.aboutAll"]);
    shop.rows = [...shop.rows, accepted("P4")]; // accepted by somebody else meanwhile, as the dialog says
    press(confirmAll);
    await screen.findByText("Liberação feita com 4 linhas. Nenhuma aceita ficou de fora.");
    expect(shop.sent.at(-1)?.body).toEqual({});
  });

  it("a lost release of all, closed and opened again, stays one release", async () => {
    open("/purchases?state=accepted");
    await box("P1");
    press(ptBR["purchases.releaseAll"]);
    await screen.findByRole("dialog");
    shop.next = "lost";
    press(confirmAll);
    await screen.findByText(ptBR["purchases.release.lost"]);
    shop.rows = [...shop.rows, accepted("P4")];
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    await box("P4");

    press(ptBR["purchases.releaseAll"]);
    await screen.findByRole("dialog");
    shop.next = refusal(429, "rate_limited"); // it says nothing of the first request
    press(confirmAll);
    await screen.findByText(ptBR["purchases.error.rate_limited"]);
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });

    press(ptBR["purchases.releaseAll"]);
    await screen.findByRole("dialog");
    press(confirmAll);
    // Not "none is left": P4 was accepted after it.
    await screen.findByText(/^Esta é a liberação que já tinha sido feita, com 3 linhas:/);
    expect(shop.releases).toHaveLength(1);
    expect(new Set(shop.sent.map(({ key }) => key)).size).toBe(1);
    expect(shop.rows.at(-1)?.state).toBe("accepted");

    // That one has its answer: the next is another.
    await box("P4");
    press(ptBR["purchases.releaseAll"]);
    await screen.findByRole("dialog");
    press(confirmAll);
    await screen.findByText(/^Liberação feita com 1 linha\./);
    expect(shop.releases).toHaveLength(2);
  });

  it("reads the list again when the dialog is closed after a lost answer", async () => {
    open("/purchases?state=accepted");
    await box("P1");
    press(ptBR["purchases.releaseAll"]);
    await screen.findByRole("dialog");
    shop.next = "lost";
    press(confirmAll);
    await screen.findByText(ptBR["purchases.release.lost"]);
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    const words = await screen.findByText(ptBR["purchases.release.unknown"]);
    await screen.findByText(ptBR["purchases.empty.accepted"]);
    await waitFor(() => {
      expect(words.closest("[role=status]")).toHaveFocus();
    });
  });

  it("does not read the list again when the dialog is closed without a request", async () => {
    open("/purchases?state=accepted");
    await box("P1");
    const reads = shop.asked.length;
    press(ptBR["purchases.releaseAll"]);
    fireEvent.keyDown(await screen.findByRole("dialog"), { key: "Escape" });
    await waitFor(() => {
      expect(screen.getByRole("button", { name: ptBR["purchases.releaseAll"] })).toHaveFocus();
    });
    expect(shop.asked).toHaveLength(reads);
  });

  it("shows what changed instead of releasing it", async () => {
    open("/purchases?state=accepted");
    fireEvent.click(await box("P1"));
    fireEvent.click(await box("P2"));
    shop.elsewhere("P1", { state: "proposed" });
    press(ptBR["purchases.release"]);
    await screen.findByRole("dialog");
    press(confirm);
    await screen.findByText(/^Nada foi gravado: 1 sugestão mudou/);
    expect(
      screen.getByText(ptBR["purchases.changed.proposed"], { exact: false }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(shop.releases).toEqual([]);
    expect(await box("P2")).toBeChecked();
  });

  it("says when there is nothing to release any more", async () => {
    open("/purchases?state=accepted");
    await box("P1");
    press(ptBR["purchases.releaseAll"]);
    await screen.findByRole("dialog");
    shop.next = refusal(409, "nothing_to_release");
    press(confirmAll);
    expect(await screen.findByText(ptBR["purchases.error.nothing_to_release"])).toBeInTheDocument();
  });

  it("downloads the file of a release", async () => {
    const saved: string[] = [];
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      saved.push(this.download);
    });
    URL.createObjectURL = () => "blob:test";
    URL.revokeObjectURL = vi.fn();
    shop.releases = [
      { id: "r1", created_at: "2026-12-27T10:00:00Z", created_by: "user-2", lines: 1234 },
    ];
    const made = { id: "e1", kind: "release", release_id: "r1", format: "xlsx", status: "ready" };
    const answer = shop.answer();
    fakeProvider().api = (request) =>
      request.url.endsWith("/exports/e1/download") ? new Response("PK") : answer(request);
    openApp("/purchases/releases", session);
    const row = (await screen.findByRole("cell", { name: "1.234" })).closest("tr") as HTMLElement;
    fireEvent.change(within(row).getByRole("combobox", { name: /^Formato: liberação de / }), {
      target: { value: "xlsx" },
    });
    shop.next = Response.json(made, { status: 202 });
    fireEvent.click(within(row).getByRole("button", { name: /^Baixar: liberação de / }));
    await waitFor(() => {
      expect(saved).toEqual(["release-r1.xlsx"]);
    });
    expect(shop.sent.map(({ path, body }) => [path, body])).toEqual([
      ["/purchase-releases/r1/exports", { format: "xlsx" }],
    ]);
  });

  it("lists the earlier releases, the newest first", async () => {
    shop.releases = [
      { id: "r2", created_at: "2026-12-28T10:00:00Z", created_by: "user-1", lines: 2 },
      { id: "r1", created_at: "2026-12-27T10:00:00Z", created_by: "user-2", lines: 1 },
    ];
    open("/purchases");
    fireEvent.click(await screen.findByRole("link", { name: ptBR["purchases.releases.title"] }));
    await waitFor(() => {
      expect(screen.getAllByRole("rowheader")).toHaveLength(2);
    });
    const rows = screen.getAllByRole("rowheader").map((one) => one.closest("tr") as HTMLElement);
    expect(rows.map((row) => row.textContent)).toEqual([
      expect.stringMatching(/^28\/12\/2026.*você2/),
      expect.stringMatching(/^27\/12\/2026.*outra pessoa1/),
    ]);
    expect(await axeViolations()).toEqual([]);
  });

  it("says when there are none yet", async () => {
    open("/purchases/releases");
    expect(await screen.findByText(ptBR["purchases.releases.none"])).toBeInTheDocument();
  });
});
