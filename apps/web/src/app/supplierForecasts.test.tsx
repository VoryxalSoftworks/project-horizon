/** A forecast on its way to a supplier: prepared, looked at, sent, and taken out of the portal. */
import { Session } from "@horizon/web-kit/session";
import { fakeProvider } from "@horizon/web-kit/testing";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  copy,
  FakeSuppliers,
  OPEN,
  plan,
  PLANNER,
  READER,
  refusal,
  share,
  supplier,
} from "../features/suppliers/supplierFixtures";
import { OFTEN_MS } from "../features/suppliers/useCopies";
import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { openApp } from "../test/app";
import { ptBR } from "../test/intl";

const ONE = "/suppliers/s1/forecasts/c1";
const SEND = "Enviar a Embalagens Aurora";

let session: Session;
let shop: FakeSuppliers;

function open(path: string, me = PLANNER) {
  fakeProvider().api = shop.answer(me);
  return openApp(path, session);
}

const press = (name: string | RegExp) => {
  fireEvent.click(screen.getByRole("button", { name }));
};
const says = (text: string | RegExp) => screen.findByText(text);
const dialog = () => screen.findByRole("dialog");
const confirm = async (name: string) => {
  fireEvent.click(within(await dialog()).getByRole("button", { name }));
};
const writes = () => shop.sent.map(({ path }) => path);

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  session = new Session();
  shop = new FakeSuppliers();
});

afterEach(() => {
  vi.useRealTimers();
  session.close();
  localStorage.clear();
});

describe("one forecast", () => {
  it("is prepared, looked at as the supplier will see it, and sent after the confirmation", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    shop.quick = false;
    const router = open("/suppliers/s1");
    fireEvent.click(await screen.findByRole("button", { name: /^Preparar nova previsão/ }));
    expect(await says(ptBR["suppliers.copy.comesHere"])).toBeInTheDocument();
    expect(router.state.location.pathname).toBe(ONE);
    expect(screen.queryByRole("button", { name: SEND })).toBeNull();
    shop.prepare();
    await vi.advanceTimersByTimeAsync(OFTEN_MS);

    const table = await screen.findByRole("table", { name: /^Garrafas: demanda esperada/ });
    expect(within(table).getAllByRole("rowheader")).toHaveLength(2);
    expect(within(table).getByText("789")).toBeInTheDocument();
    expect(await says(/^Isto é o que Embalagens Aurora verá/)).toBeInTheDocument();

    press(SEND);
    const question = await dialog();
    expect(question).toHaveTextContent("Embalagens Aurora");
    expect(question).toHaveTextContent("Garrafas, 2 itens, 2 períodos");
    expect(question).toHaveTextContent("Itens: A-1, A-2");
    expect(question).toHaveTextContent(ptBR["suppliers.send.forGood"]);
    expect(within(question).getByRole("button", { name: ptBR["suppliers.keep"] })).toHaveFocus();
    expect(writes()).toEqual(["/supplier-copies"]);

    await confirm("Enviar previsão");
    const said = await says("Previsão enviada. O fornecedor já pode lê-la no portal.");
    expect(await says(/^Enviada por você em/)).toBeInTheDocument();
    expect(said).toHaveFocus();
    expect(shop.sent.at(-1)).toMatchObject({
      path: "/supplier-copies:send",
      body: { copy_ids: ["c1"] },
    });
  });

  it("is not sent when it is closed, and the focus goes back", async () => {
    shop.copies = [copy()];
    open(ONE);
    const button = await screen.findByRole("button", { name: SEND });
    fireEvent.click(button);
    await confirm(ptBR["suppliers.keep"]);
    await waitFor(() => {
      expect(button).toHaveFocus();
    });
    expect(shop.sent).toEqual([]);
  });

  it("names the first items, and counts the others and the missing ones", async () => {
    const items = Array.from({ length: 13 }, (_, at) => ({
      item_code: `I${String(at)}`,
      own_code: null,
    }));
    shop.shares = [share({ items, lines: 13 })];
    shop.copies = [copy({ lines: 12, missing: ["I0"] })];
    open(ONE);
    fireEvent.click(await screen.findByRole("button", { name: SEND }));
    const question = await dialog();
    expect(question).toHaveTextContent("12 itens");
    expect(question).toHaveTextContent(/Itens: I1, .*I10 e mais 2/);
    expect(screen.getByText(/^1 item não está no plano, .*: I0$/)).toBeInTheDocument();
  });

  it("is refused when it changed, and can be prepared again", async () => {
    shop.copies = [copy()];
    const router = open(ONE);
    fireEvent.click(await screen.findByRole("button", { name: SEND }));
    shop.next = refusal("supplier_copy_outdated");
    await confirm("Enviar previsão");
    expect(await says(ptBR["suppliers.copy.outdated"])).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: SEND })).toBeNull();
    const again = screen.getByRole("button", { name: ptBR["suppliers.copy.again"] });
    await waitFor(() => {
      expect(again).toHaveFocus();
    });
    fireEvent.click(again);
    await waitFor(() => {
      expect(router.state.location.pathname).toBe("/suppliers/s1/forecasts/c2");
    });
    expect(await screen.findByRole("button", { name: SEND })).toBeInTheDocument();
  });

  it.each([
    ["a newer plan", { plans: [plan(), plan({ id: "v2", published_at: "2027-01-01T12:00:00Z" })] }],
    ["another share", { shares: [share({ revision: 2 })] }],
  ])("offers no sending after %s", async (_, change) => {
    shop.copies = [copy()];
    Object.assign(shop, change);
    open(ONE);
    expect(await says(ptBR["suppliers.copy.outdated"])).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: SEND })).toBeNull();
  });

  it("is taken as sent when only the answer was lost", async () => {
    shop.copies = [copy()];
    open(ONE);
    fireEvent.click(await screen.findByRole("button", { name: SEND }));
    shop.next = "lost";
    await confirm("Enviar previsão");
    expect(await says(/^Previsão enviada\./)).toBeInTheDocument();
    expect(writes()).toEqual(["/supplier-copies:send"]);
  });

  it("does not say that it was not sent when nothing can tell", async () => {
    shop.copies = [copy()];
    open(ONE);
    fireEvent.click(await screen.findByRole("button", { name: SEND }));
    shop.next = "down";
    await confirm("Enviar previsão");
    expect(await says(ptBR["suppliers.error.maybe_sent"])).toBeInTheDocument();
    await confirm(ptBR["suppliers.keep"]);
    expect(await says(ptBR["suppliers.error.unreachable"])).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: SEND })).toBeNull();
    shop.isDown = false;
    press(ptBR["common.retry"]);
    expect(await says(/^Enviada por você em/)).toBeInTheDocument();
  });

  it("names the supplier that the copy is for, whatever the address says", async () => {
    shop.suppliers.push(supplier({ id: "s2", name: "Vidros Sul" }));
    shop.copies = [copy()];
    open("/suppliers/s2/forecasts/c1");
    expect(await screen.findByRole("button", { name: SEND })).toBeInTheDocument();
    expect(screen.queryByText(/Vidros Sul/)).toBeNull();
  });

  it("says that somebody else sent it", async () => {
    shop.copies = [copy()];
    open(ONE);
    fireEvent.click(await screen.findByRole("button", { name: SEND }));
    shop.copies = [copy({ ...OPEN, sent_by: "other" })];
    await confirm("Enviar previsão");
    expect(await says(ptBR["suppliers.error.supplier_copy_wrong_state"])).toBeInTheDocument();
    await confirm(ptBR["suppliers.keep"]);
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: SEND })).toBeNull();
    });
    expect(screen.getByRole("heading", { level: 1 })).toHaveFocus();
  });

  it("is withdrawn after the question", async () => {
    shop.copies = [copy(OPEN)];
    open(ONE);
    fireEvent.click(await screen.findByRole("button", { name: ptBR["suppliers.copy.withdraw"] }));
    await confirm(ptBR["suppliers.copy.withdraw"]);
    expect(await says(ptBR["suppliers.copy.withdrawnSaid"])).toHaveFocus();
    expect(await says(ptBR["suppliers.copy.withdrawn"])).toBeInTheDocument();
  });

  it("says why it could not be prepared", async () => {
    shop.copies = [
      copy({ status: "failed", error_code: "preparation_failed", periods: null, lines: null }),
    ];
    open(ONE);
    expect(await says(ptBR["suppliers.failed.preparation_failed"])).toBeInTheDocument();
    expect(screen.getByRole("button", { name: ptBR["suppliers.copy.again"] })).toBeInTheDocument();
  });

  it("is only read by who may not send", async () => {
    shop.copies = [copy()];
    open(ONE, READER);
    await screen.findByRole("table");
    expect(screen.queryByRole("button", { name: SEND })).toBeNull();
  });
});

describe("forecasts for several suppliers", () => {
  beforeEach(() => {
    shop.suppliers.push(supplier({ id: "s2", code: "F-20", name: "Vidros Sul" }));
    shop.shares.push(share({ id: "h2", supplier_id: "s2", name: "Potes" }));
  });

  const prepare = async () => {
    fireEvent.click(await screen.findByRole("button", { name: "Marcar as 2 primeiras" }));
    press("Preparar 2 previsões");
    await says(ptBR["suppliers.many.ready"]);
  };

  it("are prepared, looked at and sent together, without the one left out", async () => {
    open("/suppliers/send");
    await prepare();
    press("Conferir Potes de Vidros Sul");
    expect(await screen.findByRole("table", { name: /^Potes: demanda/ })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: "Enviar Garrafas a Embalagens Aurora" }));
    press("Enviar 1 previsão");
    const question = await dialog();
    expect(question).toHaveTextContent("Vidros Sul");
    expect(question).not.toHaveTextContent("Embalagens Aurora");
    await confirm(ptBR["suppliers.keep"]);
    fireEvent.click(screen.getByRole("checkbox", { name: "Enviar Garrafas a Embalagens Aurora" }));
    press("Enviar 2 previsões");
    expect(await dialog()).toHaveTextContent(/Embalagens Aurora.*Vidros Sul/);
    await confirm("Enviar 2 previsões");
    expect(await says(/^2 previsões enviadas\./)).toHaveFocus();
    expect(shop.sent.at(-1)?.body).toEqual({ copy_ids: ["c1", "c2"] });
  });

  it("are prepared again when one changed", async () => {
    open("/suppliers/send");
    await prepare();
    press("Enviar 2 previsões");
    shop.next = refusal("supplier_copy_outdated");
    await confirm("Enviar 2 previsões");
    expect(await says(ptBR["suppliers.many.outdated"])).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Enviar \d previs/ })).toBeNull();
    press(ptBR["suppliers.many.again"]);
    expect(await screen.findByRole("button", { name: "Enviar 2 previsões" })).toBeInTheDocument();
  });

  it("keep out who was left out when they are prepared again, and what ended", async () => {
    shop.suppliers.push(supplier({ id: "s3", code: "F-30", name: "Rolhas Norte" }));
    shop.shares.push(share({ id: "h3", supplier_id: "s3", name: "Rolhas" }));
    open("/suppliers/send");
    fireEvent.click(await screen.findByRole("button", { name: "Marcar as 3 primeiras" }));
    press("Preparar 3 previsões");
    await says(ptBR["suppliers.many.ready"]);
    expect(screen.getByRole("heading", { level: 1 })).toHaveFocus();
    fireEvent.click(screen.getByRole("checkbox", { name: "Enviar Potes a Vidros Sul" }));
    press("Enviar 2 previsões");
    shop.next = refusal("supplier_copy_outdated");
    await confirm("Enviar 2 previsões");
    await says(ptBR["suppliers.many.outdated"]);
    shop.shares = shop.shares.map((one) =>
      one.id === "h3" ? { ...one, ended_at: "2027-01-01T12:00:00Z" } : one,
    );
    press(ptBR["suppliers.many.again"]);
    expect(await says(/^1 previsão não é mais compartilhada/)).toHaveFocus();
    expect(await screen.findByRole("button", { name: "Enviar 1 previsão" })).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Enviar Potes a Vidros Sul" })).not.toBeChecked();
    expect(shop.sent.at(-1)?.body).toEqual({ share_ids: ["h1", "h2"] });
  });

  it("are shown as sent once they can be read again after a lost answer", async () => {
    open("/suppliers/send");
    await prepare();
    press("Enviar 2 previsões");
    shop.next = "down";
    await confirm("Enviar 2 previsões");
    expect(await says(ptBR["suppliers.error.maybe_sent"])).toBeInTheDocument();
    await confirm(ptBR["suppliers.keep"]);
    expect(await says(ptBR["suppliers.error.unreachable"])).toBeInTheDocument();
    expect(screen.queryByText(/Nada foi enviado/)).toBeNull();
    shop.isDown = false;
    press(ptBR["common.retry"]);
    expect(await says(ptBR["suppliers.many.someSent"])).toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Enviar" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(screen.queryByRole("button", { name: ptBR["suppliers.many.again"] })).toBeNull();
  });

  it("wait for all to be prepared, and leave out what failed", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    shop.quick = false;
    open("/suppliers/send");
    fireEvent.click(await screen.findByRole("button", { name: "Marcar as 2 primeiras" }));
    press("Preparar 2 previsões");
    expect(await says("0 de 2 prontas")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Enviar" })).toHaveAttribute("aria-disabled", "true");
    shop.prepare();
    shop.copies = shop.copies.map((one) =>
      one.id === "c2"
        ? { ...one, status: "failed", error_code: "preparation_failed", periods: null, until: null }
        : { ...one, missing: ["A-2"], missing_locations: ["L8", "L9"] },
    );
    await vi.advanceTimersByTimeAsync(OFTEN_MS);
    expect(await says(ptBR["suppliers.many.someFailed"])).toBeInTheDocument();
    expect(screen.getByText("1 fora do plano")).toBeInTheDocument();
    expect(screen.getByText("2 locais sem números")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Enviar 1 previsão" })).toBeInTheDocument();
  });

  it("are not for who only reads", async () => {
    open("/suppliers/send", READER);
    expect(await screen.findByRole("heading", { level: 1 })).not.toHaveTextContent(
      ptBR["suppliers.many.title"],
    );
    expect(shop.asked).not.toContain("/supplier-shares");
  });
});
