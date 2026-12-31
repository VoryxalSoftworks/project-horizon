/** The purchase suggestions inside the app, against a synthetic API that decides as the real one does. */
import { focused } from "@horizon/web-kit/testing";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { Session } from "../auth/session";
import {
  calculation,
  FakePurchases,
  PAGE,
  refusal,
  suggestion,
} from "../features/inventory/purchaseFixtures";
import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { openApp } from "../test/app";
import { ptBR } from "../test/intl";
import { meFixture } from "../test/me";
import { fakeProvider } from "../test/provider";

let session: Session;
let shop: FakePurchases;

function open(path = "/purchases", me?: Parameters<FakePurchases["answer"]>[0]) {
  fakeProvider().api = shop.answer(me);
  return openApp(path, session);
}

const many = (count: number) =>
  Array.from({ length: count }, (_, at) =>
    suggestion({ item_code: `P${String(at + 1).padStart(3, "0")}` }),
  );
const items = () => screen.queryAllByRole("rowheader").map((one) => one.textContent);
const listed = (codes: string[]) =>
  waitFor(() => {
    expect(items()).toEqual(codes);
  });
const box = (item: string) =>
  screen.getByRole("checkbox", { name: `Escolher: item ${item}, local L1` });
const all = () => screen.getByRole("checkbox", { name: /^Escolher todas/ });
const press = (name: string | RegExp) => {
  fireEvent.click(screen.getByRole("button", { name }));
};
const says = (text: string | RegExp) => screen.findByText(text);
const cells = (item: string) =>
  within(screen.getByRole("rowheader", { name: item }).closest("tr") as HTMLElement)
    .getAllByRole("cell")
    .map((cell) => cell.textContent);
const lastSent = () => {
  const { path, body } = shop.sent.at(-1) ?? {};
  return { path, body };
};

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  session = new Session();
  shop = new FakePurchases();
  shop.rows = [
    suggestion({ item_code: "P9" }),
    suggestion({
      ...{ item_code: "P1", below_reorder_point: false, stockout_on: null, need: 12.5 },
      ...{ minimum_order_quantity: null, lot_multiple: null, quantity: 13, suggested_quantity: 13 },
    }),
    suggestion({ item_code: "P5" }),
  ];
});

afterEach(() => {
  session.close();
  localStorage.clear();
});

describe("the list of purchase suggestions", () => {
  it("lists the proposals in the order of the API, with the numbers behind each quantity", async () => {
    open();
    await listed(["P9", "P1", "P5"]);
    expect(cells("P9").slice(1, 6)).toEqual([
      "L1",
      "96",
      "05/01/2027",
      ptBR["purchases.below"],
      "07/01/2027",
    ]);
    expect(cells("P1").slice(3, 5)).toEqual([
      ptBR["purchases.noStockout"],
      ptBR["purchases.notBelow"],
    ]);
    expect(
      await says("Calculadas em 28/12/2026, com os saldos de 27/12/2026."),
    ).toBeInTheDocument();
    expect(shop.asked).toEqual([{ state: "proposed", limit: "100" }]);

    press("Detalhes: item P9, local L1");
    expect(
      screen.getByText(
        "A posição do estoque é 130 e o nível máximo é 207,78: faltam 77,78. " +
          "Arredondado para cima em lotes de 24: 96.",
      ),
    ).toBeInTheDocument();
    const numbers = screen.getAllByRole("definition").map((one) => one.textContent);
    expect(numbers).toEqual([
      ...["130", "137,78", "207,78", "77,78", "50", "24", "96", "96"],
      ...["28/12/2026", "10 dias", "07/01/2027"],
    ]);

    press("Detalhes: item P1, local L1");
    expect(
      screen.getByText(/faltam 12,5\. Arredondado para cima em unidades inteiras: 13\./),
    ).toBeInTheDocument();
  });

  it("says that the minimum order raised the quantity", async () => {
    shop.rows = [
      suggestion({ need: 30, minimum_order_quantity: 50, quantity: 72, suggested_quantity: 72 }),
    ];
    open();
    await listed(["P1"]);
    press("Detalhes: item P1, local L1");
    expect(
      screen.getByText(/O pedido mínimo sobe isso para 50\. Arredondado .* 72\.$/),
    ).toBeInTheDocument();
  });

  it("says that a planner changed the quantity and what was calculated", async () => {
    shop.rows = [suggestion({ quantity: 120 })];
    open();
    await listed(["P1"]);
    expect(cells("P1")[2]).toBe("120calculado: 96");
    press("Detalhes: item P1, local L1");
    expect(screen.getByText(/Uma pessoa mudou para 120\./)).toBeInTheDocument();
  });

  it("keeps the state and the codes in the address", async () => {
    shop.rows = [
      suggestion({ item_code: "42", state: "rejected", reason: "budget" }),
      ...shop.rows,
    ];
    const router = open();
    await listed(["P9", "P1", "P5"]);
    press(ptBR["purchases.list.rejected"]);
    await listed(["42"]);
    expect(router.state.location.search).toEqual({ state: "rejected" });
    fireEvent.change(screen.getByLabelText(ptBR["purchases.find.item"]), {
      target: { value: " 42 " },
    });
    fireEvent.change(screen.getByLabelText(ptBR["purchases.find.location"]), {
      target: { value: "L1" },
    });
    press(ptBR["purchases.find"]);
    await waitFor(() => {
      expect(router.state.location.search).toEqual({
        state: "rejected",
        item: "42",
        location: "L1",
      });
    });
    await listed(["42"]);
    expect(shop.asked.at(-1)).toEqual({
      ...{ state: "rejected", item_code: "42", location_code: "L1", limit: "100" },
    });
    expect(cells("42")).toContain("Orçamento");
  });

  it("says why there is nothing to list", async () => {
    shop.rows = [];
    shop.calculations = [];
    const router = open();
    expect(await says(ptBR["purchases.empty.noCalculation"])).toBeInTheDocument();
    await router.navigate({ to: "/purchases", search: { item: "none" } });
    expect(await says(ptBR["inventory.none"])).toBeInTheDocument();
    await router.navigate({ to: "/purchases", search: { state: "accepted" } });
    expect(await says(ptBR["purchases.empty.accepted"])).toBeInTheDocument();
  });

  it.each([
    [0, ptBR["purchases.empty.nothingToBuy"]],
    [3, ptBR["purchases.empty.proposed"]],
  ])("tells a calculation of %s proposals from one without any left", async (proposed, words) => {
    shop.rows = [];
    shop.calculations = [calculation({ proposed })];
    open();
    expect(await says(words)).toBeInTheDocument();
  });

  it("says that a newer calculation failed, and why", async () => {
    const failed = {
      status: "failed",
      error_code: "inventory_balances_old",
      order_date: null,
    } as const;
    shop.calculations = [calculation({ id: "newer", ...failed }), calculation()];
    open();
    expect(
      await says(
        /Calculadas em 28\/12\/2026.*O último cálculo falhou: Os saldos de estoque são antigos demais\./,
      ),
    ).toBeInTheDocument();
  });

  it("offers no decision without the permission", async () => {
    open("/purchases", meFixture());
    await listed(["P9", "P1", "P5"]);
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: ptBR["purchases.accept"] }),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Mudar a quantidade/ })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Detalhes: item P9, local L1" })).toBeInTheDocument();
  });
});

describe("decisions on many suggestions", () => {
  it("accepts all that are shown, each with the revision it had", async () => {
    shop.elsewhere("P5", { quantity: 120 });
    open();
    await listed(["P9", "P1", "P5"]);
    fireEvent.click(all());
    expect(screen.getByText("3 escolhidas")).toBeInTheDocument();
    press(ptBR["purchases.accept"]);
    expect(await says("3 sugestões aceitas.")).toBeInTheDocument();
    expect(lastSent()).toEqual({
      path: "/recommendations:accept",
      body: {
        recommendations: [
          { id: "id-P9", revision: 1 },
          { id: "id-P1", revision: 1 },
          { id: "id-P5", revision: 2 },
        ],
      },
    });
    expect(await says(ptBR["purchases.empty.proposed"])).toBeInTheDocument();
  });

  it("sends 500 at most and says so", async () => {
    shop.rows = many(PAGE * 6);
    open();
    for (let page = 1; page <= 5; page += 1) {
      await waitFor(() => {
        expect(items()).toHaveLength(PAGE * page);
      });
      press(ptBR["common.more"]);
    }
    await waitFor(() => {
      expect(items()).toHaveLength(PAGE * 6);
    });
    fireEvent.click(all());
    expect(screen.getByText("500 escolhidas, o máximo de uma vez")).toBeInTheDocument();
    expect(box("P501")).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(box("P501"));
    expect(box("P501")).not.toBeChecked();
    press(ptBR["purchases.accept"]);
    await says("500 sugestões aceitas.");
    expect(lastSent().body?.recommendations).toHaveLength(500);
    expect(items()).toHaveLength(PAGE);
  }, 60_000);

  it("reads the next ones when all that were shown are decided", async () => {
    shop.rows = many(PAGE + 1);
    open();
    await waitFor(() => {
      expect(items()).toHaveLength(PAGE);
    });
    fireEvent.click(all());
    press(ptBR["purchases.accept"]);
    await listed(["P101"]);
    expect(screen.getByText("100 sugestões aceitas.")).toBeInTheDocument();
  });

  it("rejects several for one reason", async () => {
    open();
    await listed(["P9", "P1", "P5"]);
    fireEvent.click(box("P9"));
    fireEvent.click(box("P5"));
    press(ptBR["purchases.reject"]);
    const dialog = await screen.findByRole("dialog", { name: "Rejeitar 2 sugestões" });
    const confirm = within(dialog).getByRole("button", { name: "Confirmar: Rejeitar" });
    fireEvent.click(confirm);
    expect(screen.getByText(ptBR["purchases.reason.missing"])).toBeInTheDocument();
    expect(shop.sent).toEqual([]);
    const reason = screen.getByLabelText(ptBR["purchases.reason"]);
    fireEvent.change(reason, { target: { value: "budget" } });
    fireEvent.click(confirm);
    await says("2 sugestões rejeitadas.");
    expect(lastSent().body).toMatchObject({ reason: "budget" });
    await listed(["P1"]);
  });

  it("takes acceptances back", async () => {
    shop.elsewhere("P9", {
      state: "accepted",
      decided_by: "user-2",
      decided_at: "2026-12-28T10:00:00Z",
    });
    open("/purchases?state=accepted");
    await listed(["P9"]);
    expect(cells("P9")[6]).toMatch(/^Por outra pessoa, 28\/12\/2026/);
    fireEvent.click(box("P9"));
    press(ptBR["purchases.reopen"]);
    await says(/^1 decisão desfeita\./);
    expect(shop.rows[0]?.state).toBe("proposed");
    expect(await says(ptBR["purchases.empty.accepted"])).toBeInTheDocument();
  });

  it("changes a quantity, and says why the API refuses one", async () => {
    open();
    await listed(["P9", "P1", "P5"]);
    fireEvent.click(box("P9"));
    press("Mudar a quantidade: item P9, local L1");
    const field = await screen.findByLabelText(ptBR["purchases.column.quantity"]);
    expect(field).toHaveValue("96");
    expect(field).toHaveAccessibleDescription("Calculado: 96. Pedido mínimo: 50. Lotes de 24.");
    const send = (text: string) => {
      fireEvent.change(field, { target: { value: text } });
      press("Confirmar: Mudar");
    };
    send("0");
    expect(field).toHaveAccessibleDescription(new RegExp(ptBR["purchases.quantity.wrong"]));
    expect(shop.sent).toEqual([]);

    shop.next = refusal(422, "invalid_order_quantity");
    send("100");
    expect(await says(ptBR["purchases.error.invalid_order_quantity"])).toBeInTheDocument();

    send("1.200,5");
    await says(ptBR["purchases.done.quantity"]);
    expect(lastSent()).toEqual({
      path: "/recommendations/id-P9/quantity",
      body: { revision: 1, quantity: 1200.5 },
    });
    expect(cells("P9")[2]).toBe("1.200,5calculado: 96");
    expect(box("P9")).toBeChecked(); // still chosen, and with its new revision
    press(ptBR["purchases.accept"]);
    await says("1 sugestão aceita.");
    expect(lastSent().body?.recommendations).toEqual([{ id: "id-P9", revision: 2 }]);
  });
});

describe("what another person changed", () => {
  it("shows what changed meanwhile, keeps the others chosen and sends nothing by itself", async () => {
    shop.rows = ["P1", "P2", "P3", "P4", "P5", "P6"].map((item_code) => suggestion({ item_code }));
    open();
    await listed(["P1", "P2", "P3", "P4", "P5", "P6"]);
    fireEvent.click(all());
    shop.elsewhere("P1", { quantity: 120 });
    shop.elsewhere("P2", { state: "accepted", decided_by: "user-2" });
    shop.elsewhere("P3", { state: "rejected", decided_by: "user-1", reason: "budget" });
    shop.elsewhere("P4", { state: "exported", release_id: "r" });
    shop.elsewhere("P5", { state: "expired" });
    const before = shop.rows;
    press(ptBR["purchases.accept"]);
    await says(/^Nada foi gravado: 5 sugestões mudaram/);
    const changes = within(screen.getByRole("region", { name: ptBR["purchases.changed.title"] }));
    expect(changes.getAllByRole("listitem").map((one) => one.textContent)).toEqual([
      "Item P1, local L1 A quantidade agora é 120; era 96.",
      "Item P2, local L1 Aceita por outra pessoa.",
      "Item P3, local L1 Rejeitada por você: Orçamento.",
      "Item P4, local L1 Já está em uma liberação.",
      "Item P5, local L1 Expirou: há um cálculo mais novo.",
    ]);
    expect(items()).toEqual(["P1", "P6"]);
    expect(cells("P1")[2]).toBe("120calculado: 96");
    expect([box("P1"), box("P6")].map((one) => (one as HTMLInputElement).checked)).toEqual([
      false,
      true,
    ]);
    expect(shop.sent).toHaveLength(1);
    expect(shop.rows).toEqual(before);

    press(ptBR["purchases.accept"]);
    await says("1 sugestão aceita.");
    expect(lastSent().body?.recommendations).toEqual([{ id: "id-P6", revision: 1 }]);
  });

  it.each(["accept", "reopen"] as const)(
    "finds that a decision whose answer was lost was made: %s",
    async (how) => {
      const state = how === "accept" ? "proposed" : "accepted";
      shop.rows = [suggestion({ item_code: "P1", state }), suggestion({ item_code: "P2", state })];
      open(`/purchases?state=${state}`);
      await listed(["P1", "P2"]);
      fireEvent.click(all());
      shop.next = "lost";
      press(ptBR[`purchases.${how}`]);
      await says(ptBR["purchases.lost"]);
      expect(items()).toEqual(["P1", "P2"]);
      press(ptBR[`purchases.${how}`]);
      await says(how === "accept" ? "2 sugestões aceitas." : /^2 decisões desfeitas\./);
      expect(shop.rows.map(({ revision }) => revision)).toEqual([2, 2]); // once
      await listed([]);
    },
  );

  it("does not take somebody else's acceptance for its own", async () => {
    open();
    await listed(["P9", "P1", "P5"]);
    fireEvent.click(box("P9"));
    shop.elsewhere("P9", { state: "accepted", decided_by: "user-2" });
    press(ptBR["purchases.accept"]);
    expect(await says(/^Nada foi gravado: 1 sugestão mudou/)).toBeInTheDocument();
  });

  it("reads the list again when newer calculations deleted some", async () => {
    open();
    await listed(["P9", "P1", "P5"]);
    fireEvent.click(box("P9"));
    shop.rows = [suggestion({ item_code: "N1" })];
    press(ptBR["purchases.accept"]);
    await says(ptBR["purchases.gone"]);
    await listed(["N1"]);
    expect(shop.sent).toHaveLength(1);
  });

  it("keeps what is chosen when a decision is refused for another reason", async () => {
    open();
    await listed(["P9", "P1", "P5"]);
    fireEvent.click(box("P9"));
    shop.next = refusal(429, "rate_limited");
    press(ptBR["purchases.accept"]);
    expect(await says(ptBR["purchases.error.rate_limited"])).toBeInTheDocument();
    expect(box("P9")).toBeChecked();
  });
});

describe("how an action ended", () => {
  const status = () => screen.getAllByRole("status").map((one) => one.textContent);

  it.each(["list", "filter"] as const)(
    "does not bring back the message of an earlier action, nor move the focus, on the way back to a %s",
    async (what) => {
      const router = open();
      await listed(["P9", "P1", "P5"]);
      fireEvent.click(box("P9"));
      press(ptBR["purchases.accept"]);
      await says("1 sugestão aceita.");
      await router.navigate({
        to: "/purchases",
        search: what === "list" ? { state: "accepted" } : { item: "P5" },
      });
      await listed(what === "list" ? ["P9"] : ["P5"]);
      expect(screen.queryByText("1 sugestão aceita.")).not.toBeInTheDocument();
      const link = screen.getByRole("link", { name: ptBR["purchases.releases.title"] });
      link.focus();
      await router.navigate({ to: "/purchases", search: {} });
      await listed(["P1", "P5"]);
      expect(screen.queryByText("1 sugestão aceita.")).not.toBeInTheDocument();
      expect(link).toHaveFocus();
    },
  );

  it.each([
    ["made", "1 sugestão aceita.", ["P9"]],
    ["changed", /^Nada foi gravado: 1 sugestão mudou desde que você leu a lista\.$/, []],
    ["lost", ptBR["purchases.lost.away"], ["P9"]],
  ] as const)(
    "shows an answer that arrives after a change of list, and leaves the focus where it is: %s",
    async (how, words, accepted) => {
      open();
      await listed(["P9", "P1", "P5"]);
      fireEvent.click(box("P9"));
      if (how === "changed") shop.elsewhere("P9", { quantity: 120 });
      if (how === "lost") shop.next = "lost";
      const answer = shop.hold();
      press(ptBR["purchases.accept"]);
      const list = screen.getByRole("button", { name: ptBR["purchases.list.accepted"] });
      list.focus();
      fireEvent.click(list);
      await screen.findByRole("heading", { name: ptBR["purchases.list.accepted"] });
      await waitFor(() => {
        expect(shop.asked.at(-1)).toMatchObject({ state: "accepted" });
      });
      const reads = shop.asked.length;
      answer();
      await says(words);
      expect(status()).toContainEqual(expect.stringMatching(words));
      expect(list).toHaveFocus();
      await waitFor(() => {
        expect(shop.asked).toHaveLength(reads + 1); // the action may have changed this list
      });
      await listed([...accepted]);
      if (how === "changed")
        expect(
          screen.getByRole("region", { name: ptBR["purchases.changed.title"] }),
        ).toHaveTextContent("Item P9, local L1 A quantidade agora é 120; era 96.");
    },
  );

  it("keeps what is chosen in another filter when an answer arrives", async () => {
    const router = open();
    await listed(["P9", "P1", "P5"]);
    fireEvent.click(box("P9"));
    const answer = shop.hold();
    press(ptBR["purchases.accept"]);
    await router.navigate({ to: "/purchases", search: { item: "P5" } });
    await listed(["P5"]);
    fireEvent.click(box("P5"));
    const field = screen.getByLabelText(ptBR["purchases.find.item"]);
    field.focus();
    const reads = shop.asked.length;
    answer();
    await says("1 sugestão aceita.");
    await waitFor(() => {
      expect(shop.asked).toHaveLength(reads + 1);
    });
    await listed(["P5"]);
    expect(box("P5")).toBeChecked();
    expect(field).toHaveFocus();
  });

  it("takes the focus of a row that a late answer reads again", async () => {
    shop.rows = [...shop.rows, suggestion({ item_code: "A1", state: "accepted" })];
    open();
    await listed(["P9", "P1", "P5"]);
    fireEvent.click(box("P9"));
    const answer = shop.hold();
    press(ptBR["purchases.accept"]);
    press(ptBR["purchases.list.accepted"]);
    await listed(["A1"]);
    box("A1").focus();
    answer();
    const words = await says("1 sugestão aceita.");
    await focused(() => words);
  });

  it("shows an answer on the way back to its list, without the choice that is gone", async () => {
    open();
    await listed(["P9", "P1", "P5"]);
    fireEvent.click(all());
    shop.elsewhere("P9", { quantity: 120 });
    const answer = shop.hold();
    press(ptBR["purchases.accept"]);
    press(ptBR["purchases.list.accepted"]);
    await says(ptBR["purchases.empty.accepted"]);
    press(ptBR["purchases.list.proposed"]);
    await listed(["P9", "P1", "P5"]);
    answer();
    await says(/^Nada foi gravado: 1 sugestão mudou desde que você leu a lista\.$/);
    await listed(["P9", "P1", "P5"]);
    expect(cells("P9")[2]).toBe("120calculado: 96");
    expect(box("P1")).not.toBeChecked();
  });

  it("does not choose again what was refused, on the way back after a late answer", async () => {
    open();
    await listed(["P9", "P1", "P5"]);
    fireEvent.click(all());
    shop.elsewhere("P9", { quantity: 120 });
    const answer = shop.hold();
    press(ptBR["purchases.accept"]);
    press(ptBR["purchases.list.accepted"]);
    await says(ptBR["purchases.empty.accepted"]);
    answer();
    await says(/^Nada foi gravado: 1 sugestão mudou desde que você leu a lista\.$/);
    press(ptBR["purchases.list.proposed"]);
    await listed(["P9", "P1", "P5"]);
    expect(cells("P9")[2]).toBe("120calculado: 96");
    expect(all()).not.toBeChecked();
    expect(screen.getByText("Nenhuma escolhida")).toBeInTheDocument();
  });

  it("leaves the list alone when a late answer says that nothing was done", async () => {
    open();
    await listed(["P9", "P1", "P5"]);
    fireEvent.click(box("P9"));
    shop.next = refusal(429, "rate_limited");
    const answer = shop.hold();
    press(ptBR["purchases.accept"]);
    press(ptBR["purchases.list.accepted"]);
    await says(ptBR["purchases.empty.accepted"]);
    const reads = shop.asked.length;
    answer();
    await says(ptBR["purchases.error.rate_limited"]);
    expect(shop.asked).toHaveLength(reads);
  });
});

describe("automatic calculations", () => {
  const on = ptBR["purchases.automatic.on"];
  const off = ptBR["purchases.automatic.off"];
  const turnOff = () => screen.findByRole("button", { name: ptBR["purchases.automatic.turnOff"] });
  const turnOn = () => screen.findByRole("button", { name: ptBR["purchases.automatic.turnOn"] });

  it.each([
    [true, on],
    [false, off],
  ])("says whether calculations start by themselves: %s", async (automatic, words) => {
    shop.automatic = automatic;
    open();
    expect(await says(words)).toBeInTheDocument();
    for (const list of ["accepted", "rejected"] as const) {
      press(ptBR[`purchases.list.${list}`]);
      await screen.findByRole("heading", { name: ptBR[`purchases.list.${list}`] });
      expect(screen.getByText(words)).toBeInTheDocument();
    }
  });

  it("keeps the list when the setting cannot be read", async () => {
    shop.settingsRefused = refusal(429, "rate_limited");
    open();
    await listed(["P9", "P1", "P5"]);
    expect(await says(ptBR["purchases.error.rate_limited"])).toBeInTheDocument();
    expect(screen.queryByText(on)).not.toBeInTheDocument();
    shop.settingsRefused = undefined;
    press(ptBR["common.retry"]);
    expect(await says(on)).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: ptBR["purchases.automatic.title"] })).toHaveFocus();
  });

  it("turns automatic calculations off and on, and says what each does", async () => {
    open();
    const button = await turnOff();
    expect(button).toHaveAccessibleDescription(ptBR["purchases.automatic.about"]);
    fireEvent.click(button);
    expect(await says(ptBR["purchases.automatic.turnedOff"])).toBeInTheDocument();
    expect(screen.getByText(off)).toBeInTheDocument();
    expect(lastSent()).toEqual({
      path: "/inventory/replenishment-settings",
      body: { automatic: false },
    });
    fireEvent.click(await turnOn());
    expect(await says(ptBR["purchases.automatic.turnedOn"])).toBeInTheDocument();
    expect(screen.getByText(on)).toBeInTheDocument();
    expect(lastSent().body).toEqual({ automatic: true });
  });

  it("only shows the setting without the permission", async () => {
    open("/purchases", meFixture());
    expect(await says(on)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: ptBR["purchases.automatic.turnOff"] }),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(ptBR["purchases.automatic.about"])).not.toBeInTheDocument();
    expect(shop.sent).toEqual([]);
  });

  it("says that a change was refused and shows what is saved", async () => {
    open();
    const button = await turnOff();
    shop.automatic = false; // somebody else turned it off meanwhile
    shop.next = refusal(403, "forbidden");
    fireEvent.click(button);
    expect(
      await says(`A mudança não foi feita. ${ptBR["purchases.error.forbidden"]}`),
    ).toBeInTheDocument();
    expect(screen.getByText(off)).toBeInTheDocument();
    expect(await turnOn()).toBeInTheDocument();
  });

  it("reads what is saved when the answer is lost", async () => {
    open();
    const button = await turnOff();
    shop.next = "lost";
    fireEvent.click(button);
    expect(await says(ptBR["purchases.automatic.lost"])).toBeInTheDocument();
    expect(screen.getByText(off)).toBeInTheDocument();
  });

  it("says that the state is not known when it cannot be read after a refusal", async () => {
    open();
    const button = await turnOff();
    shop.next = refusal(403, "forbidden");
    shop.settingsRefused = refusal(429, "rate_limited");
    fireEvent.click(button);
    expect(await says(ptBR["purchases.automatic.notKnown"])).toBeInTheDocument();
    expect(screen.queryByText(on)).not.toBeInTheDocument();
    expect(screen.queryByText(off)).not.toBeInTheDocument();
    shop.settingsRefused = undefined;
    press(ptBR["common.retry"]);
    expect(await says(on)).toBeInTheDocument();
    expect(screen.queryByText(ptBR["purchases.automatic.notKnown"])).not.toBeInTheDocument();
  });
});
