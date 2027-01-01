/** Who the suppliers are, who comes in for them, and what they get, inside the app. */
import { Session } from "@horizon/web-kit/session";
import { fakeProvider } from "@horizon/web-kit/testing";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LOOK_MS } from "../features/suppliers/PeopleCard";
import {
  ADMIN,
  copy,
  FakeSuppliers,
  OPEN,
  person,
  plan,
  PLANNER,
  READER,
  refusal,
  share,
  supplier,
} from "../features/suppliers/supplierFixtures";
import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { openApp } from "../test/app";
import { ptBR } from "../test/intl";

let session: Session;
let shop: FakeSuppliers;

function open(path: string, me = ADMIN) {
  fakeProvider().api = shop.answer(me);
  return openApp(path, session);
}

const press = (name: string | RegExp) => {
  fireEvent.click(screen.getByRole("button", { name }));
};
const write = (label: string, value: string) => {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
};
const says = (text: string | RegExp) => screen.findByText(text);
const dialog = () => screen.findByRole("dialog");
const confirm = async (name: string) => {
  fireEvent.click(within(await dialog()).getByRole("button", { name }));
};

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

describe("the list of suppliers", () => {
  it("lists those in use, and those that ended when asked", async () => {
    shop.suppliers.push(supplier({ id: "s9", name: "Antiga", ended_at: "2026-11-02T12:00:00Z" }));
    open("/suppliers");
    expect(await screen.findByRole("rowheader")).toHaveTextContent("Embalagens Aurora");
    fireEvent.click(screen.getByRole("checkbox", { name: ptBR["suppliers.showEnded"] }));
    await waitFor(() => {
      expect(screen.getByRole("rowheader")).toHaveTextContent("Antiga");
    });
    expect(screen.getByRole("cell", { name: /02\/11\/2026|2 de nov/ })).toBeInTheDocument();
  });

  it("makes a supplier once, though the answer was lost, and opens it", async () => {
    const router = open("/suppliers");
    await screen.findByRole("rowheader");
    press(ptBR["suppliers.new"]);
    write(ptBR["suppliers.code"], " F-20 ");
    press(ptBR["suppliers.make"]);
    expect(await says(ptBR["suppliers.required"])).toBeInTheDocument();
    expect(shop.sent).toEqual([]);
    write(ptBR["suppliers.name"], "Vidros Sul");
    shop.next = "lost";
    press(ptBR["suppliers.make"]);
    await screen.findByRole("alert");
    press(ptBR["suppliers.make"]);
    await waitFor(() => {
      expect(router.state.location.pathname).toMatch(/^\/suppliers\/s\d$/);
    });
    expect(shop.sent.map(({ body }) => body)).toEqual([
      { code: "F-20", name: "Vidros Sul" },
      { code: "F-20", name: "Vidros Sul" },
    ]);
    expect(shop.sent[0]?.key).toBe(shop.sent[1]?.key);
  });

  it("asks with a new key after a refusal", async () => {
    open("/suppliers");
    await screen.findByRole("rowheader");
    press(ptBR["suppliers.new"]);
    write(ptBR["suppliers.code"], "F-10");
    write(ptBR["suppliers.name"], "Outra");
    shop.next = refusal("supplier_code_taken");
    press(ptBR["suppliers.make"]);
    expect(await says(ptBR["suppliers.error.supplier_code_taken"])).toBeInTheDocument();
    press(ptBR["suppliers.make"]);
    await waitFor(() => {
      expect(shop.sent).toHaveLength(2);
    });
    expect(shop.sent[0]?.key).not.toBe(shop.sent[1]?.key);
  });

  it("gives each role only what it may do", async () => {
    open("/suppliers", READER);
    await screen.findByRole("rowheader");
    expect(screen.queryByRole("button", { name: ptBR["suppliers.new"] })).toBeNull();
    expect(screen.queryByRole("link", { name: ptBR["suppliers.many.link"] })).toBeNull();
  });
});

describe("one supplier", () => {
  it("changes its names, and says so", async () => {
    open("/suppliers/s1");
    await screen.findByRole("heading", { level: 1 });
    press(ptBR["suppliers.change"]);
    write(ptBR["suppliers.name"], "Aurora S.A.");
    press(ptBR["suppliers.save"]);
    expect(await screen.findByRole("heading", { level: 1, name: "Aurora S.A." })).toBeVisible();
    expect(screen.getByText(ptBR["suppliers.saved"])).toHaveFocus();
    expect(shop.sent.at(-1)).toMatchObject({ method: "PUT", body: { code: "F-10" } });
  });

  it("ends it only after the question, and leaves nothing to do", async () => {
    open("/suppliers/s1");
    await screen.findByRole("heading", { level: 1 });
    press(ptBR["suppliers.end"]);
    await confirm(ptBR["suppliers.keep"]);
    await waitFor(() => {
      expect(screen.getByRole("button", { name: ptBR["suppliers.end"] })).toHaveFocus();
    });
    expect(shop.sent).toEqual([]);
    press(ptBR["suppliers.end"]);
    await confirm(ptBR["suppliers.end"]);
    expect(await says("Embalagens Aurora foi encerrado.")).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: ptBR["suppliers.end"] })).toBeNull();
    });
    expect(shop.sent.map(({ path }) => path)).toEqual(["/suppliers/s1:end"]);
    expect(screen.queryByText(ptBR["suppliers.people.title"])).toBeNull();
  });

  it("invites a person, and looks again until the invitation is out", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    open("/suppliers/s1");
    await says("compras@aurora.example");
    press(ptBR["suppliers.people.invite"]);
    write(ptBR["suppliers.people.column.email"], "sem arroba");
    press(ptBR["suppliers.people.send"]);
    expect(await says(ptBR["suppliers.people.badEmail"])).toBeInTheDocument();
    write(ptBR["suppliers.people.column.email"], "vendas@aurora.example");
    write(ptBR["suppliers.people.locale"], "en");
    press(ptBR["suppliers.people.send"]);
    expect(await says(ptBR["suppliers.people.state.inviting"])).toBeInTheDocument();
    expect(shop.sent[0]?.body).toEqual({ email: "vendas@aurora.example", locale: "en" });
    shop.people = shop.people.map((one) =>
      one.state === "inviting" ? { ...one, state: "invited" } : one,
    );
    await vi.advanceTimersByTimeAsync(LOOK_MS);
    expect(await says(ptBR["suppliers.people.state.invited"])).toBeInTheDocument();
  });

  it("renews an access, and ends one after the question", async () => {
    shop.people = [person(), person({ id: "p0", email: "fim@aurora.example", state: "ended" })];
    open("/suppliers/s1");
    await says("compras@aurora.example");
    expect(screen.getAllByRole("button", { name: /^Encerrar o acesso de/ })).toHaveLength(1);
    press("Renovar o acesso de compras@aurora.example");
    expect(
      await says("O acesso de compras@aurora.example foi renovado por um ano."),
    ).toBeInTheDocument();
    press("Encerrar o acesso de compras@aurora.example");
    await confirm(ptBR["suppliers.people.end"]);
    const said = await says("O acesso de compras@aurora.example foi encerrado.");
    await waitFor(() => {
      expect(said).toHaveFocus();
    });
    expect(shop.sent.map(({ path }) => path)).toEqual([
      "/suppliers/s1/people/p1:renew",
      "/suppliers/s1/people/p1:end",
    ]);
  });

  it("keeps the addresses, and every button, from who only reads", async () => {
    shop.copies = [copy(OPEN)];
    open("/suppliers/s1", READER);
    await screen.findByRole("link", { name: /^Ver o que o fornecedor lê/ });
    expect(shop.asked).not.toContain("/suppliers/s1/people");
    expect(shop.asked).not.toContain("/members");
    const main = within(screen.getByRole("main"));
    expect(main.queryAllByRole("button")).toEqual([]);
    expect(main.getByText(/Enviada por outra pessoa/)).toBeInTheDocument();
  });

  it("shows which copy it reads, who sent it, how many opened it, and a newer plan", async () => {
    shop.copies = [
      copy({ id: "c2" }),
      copy({ ...OPEN, openings: 2, first_opened_at: "2026-12-29T12:00:00Z" }),
    ];
    shop.plans.push(plan({ id: "v2", published_at: "2026-12-30T12:00:00Z" }));
    open("/suppliers/s1");
    expect(await says(/Enviada por planejamento@acme\.example/)).toHaveTextContent(
      /2 pessoas a abriram/,
    );
    expect(screen.getByText(ptBR["suppliers.copy.newerPlan"])).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Conferir e enviar: Garrafas" })).toHaveAttribute(
      "href",
      "/suppliers/s1/forecasts/c2",
    );
  });

  it("stops sharing after the question", async () => {
    open("/suppliers/s1", PLANNER);
    await screen.findByRole("heading", { level: 3, name: "Garrafas" });
    press("Parar de compartilhar Garrafas");
    await confirm(ptBR["suppliers.shares.end"]);
    expect(await says("Garrafas não é mais compartilhado.")).toHaveFocus();
    expect(await says(ptBR["suppliers.shares.none"])).toBeInTheDocument();
  });

  it("says that a supplier is not there", async () => {
    open("/suppliers/nope");
    expect(await says(ptBR["suppliers.error.supplier_not_found"])).toBeInTheDocument();
  });
});

describe("what a supplier gets", () => {
  const NEW = "/suppliers/s1/shares/new";

  it("is written from two columns of a spreadsheet", async () => {
    const router = open(NEW, PLANNER);
    await screen.findByLabelText(ptBR["suppliers.shares.items"]);
    write(ptBR["suppliers.shares.name"], "Tampas");
    write(ptBR["suppliers.shares.items"], "A-1\t789\nA-2;  \n\n A-3 ");
    write(ptBR["suppliers.shares.periods"], "4");
    press(ptBR["suppliers.save"]);
    await waitFor(() => {
      expect(router.state.location.pathname).toBe("/suppliers/s1");
    });
    expect(shop.sent[0]?.body).toEqual({
      supplier_id: "s1",
      name: "Tampas",
      scope: "default",
      items: [
        { item_code: "A-1", own_code: "789" },
        { item_code: "A-2", own_code: null },
        { item_code: "A-3", own_code: null },
      ],
      locations: null,
      by_location: false,
      periods: 4,
    });
  });

  it("warns that each location will be seen, and takes the locations", async () => {
    open(NEW, PLANNER);
    await screen.findByLabelText(ptBR["suppliers.shares.items"]);
    expect(screen.queryByLabelText(ptBR["suppliers.shares.locations"])).toBeNull();
    fireEvent.click(screen.getByLabelText(ptBR["suppliers.shares.places.each"]));
    expect(screen.getByText(ptBR["suppliers.shares.eachWarning"])).toBeInTheDocument();
    write(ptBR["suppliers.shares.name"], "Por loja");
    write(ptBR["suppliers.shares.items"], "A-1");
    write(ptBR["suppliers.shares.locations"], "L1\nL2");
    press(ptBR["suppliers.save"]);
    await waitFor(() => {
      expect(shop.sent[0]?.body).toMatchObject({ locations: ["L1", "L2"], by_location: true });
    });
  });

  it("names what is wrong, and goes to the first of it", async () => {
    open(NEW, PLANNER);
    await screen.findByLabelText(ptBR["suppliers.shares.items"]);
    write(ptBR["suppliers.shares.name"], "Tampas");
    write(ptBR["suppliers.shares.items"], "A-1\nA-2\nA-1;9");
    write(ptBR["suppliers.shares.periods"], "53");
    press(ptBR["suppliers.save"]);
    const items = screen.getByLabelText(ptBR["suppliers.shares.items"]);
    expect(items).toHaveFocus();
    expect(items).toHaveAccessibleDescription(/A-1 aparece mais de uma vez/);
    expect(screen.getByLabelText(ptBR["suppliers.shares.periods"])).toBeInvalid();
    expect(shop.sent).toEqual([]);
  });

  it("refuses more lines than the API takes", async () => {
    open(NEW, PLANNER);
    await screen.findByLabelText(ptBR["suppliers.shares.items"]);
    fireEvent.click(screen.getByLabelText(ptBR["suppliers.shares.places.each"]));
    const codes = (count: number) => Array.from({ length: count }, (_, at) => `X${String(at)}`);
    write(ptBR["suppliers.shares.name"], "Tudo");
    write(ptBR["suppliers.shares.items"], codes(501).join("\n"));
    write(ptBR["suppliers.shares.locations"], codes(10).join("\n"));
    press(ptBR["suppliers.save"]);
    expect(
      await says("Itens vezes locais dão 5.010 linhas, e o máximo é 5.000."),
    ).toBeInTheDocument();
  });

  it("is changed on the version that was read, and shown again when somebody was first", async () => {
    const router = open("/suppliers/s1/shares/h1", PLANNER);
    const items = await screen.findByLabelText(ptBR["suppliers.shares.items"]);
    expect(items).toHaveValue("A-1;789\nA-2");
    shop.shares = [share({ name: "Garrafas 2", revision: 2 })];
    shop.next = refusal("precondition_failed", 412);
    press(ptBR["suppliers.save"]);
    expect(await says(ptBR["suppliers.shares.changedFirst"])).toBeInTheDocument();
    expect(await screen.findByLabelText(ptBR["suppliers.shares.name"])).toHaveValue("Garrafas 2");
    press(ptBR["suppliers.save"]);
    await waitFor(() => {
      expect(router.state.location.pathname).toBe("/suppliers/s1");
    });
    expect(shop.sent.map(({ version }) => version)).toEqual(['"1"', '"2"']);
  });

  it("asks for the plan only when there is more than one", async () => {
    shop.plans.push(plan({ id: "v9", scope: "sul" }));
    open(NEW, PLANNER);
    const scope = await screen.findByLabelText(ptBR["suppliers.shares.scope"]);
    expect(scope).toHaveValue("default");
  });
});
