import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { axeViolations } from "@horizon/web-kit/testing";

import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { ptBR } from "../test/intl";
import { meFixture } from "../test/me";
import { plan } from "../features/planning/fixtures";
import * as standIn from "./standIn";
import {
  button,
  choose,
  giveReason,
  line,
  openPane,
  planner,
  PlanApi,
  press,
  readPlan,
  shown,
  signIn,
  typeIn,
  type Scene,
} from "./testing";

let scene: Scene | undefined;
const open = (...of: Parameters<typeof openPane>) => (scene = openPane(...of));

beforeEach(() => {
  sessionStorage.clear();
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
});
afterEach(() => {
  cleanup();
  scene?.pane.session.close();
  scene = undefined;
});

describe("the pane in Excel", () => {
  it("reads a plan version into a table", async () => {
    const made = open();
    await readPlan(made);
    expect(shown(made.book).map((one) => one.slice(0, 4))).toEqual([
      ["Produto: Categoria (código)", "Produto: Categoria (nome)", "04/01/2027", "11/01/2027"],
      ["BEB", "Bebidas", 1500.4, 0.05],
      ["LIM", "Limpeza", 1501.4, 0.05],
      [ptBR["planning.outside"], "", 1502.4, 0.05],
    ]);
    expect(made.book.sheets[1]?.tables).toMatchObject([{ row: 2, column: 0, height: 4, width: 4 }]);
    await screen.findByText(/Janeiro/, { selector: "p" });
  });

  it("reads two levels, a filter and longer periods", async () => {
    const made = open();
    await signIn();
    await choose(ptBR["excel.read.plan"], plan.id);
    await choose(ptBR["excel.read.rows"], "product.3");
    await choose(ptBR["excel.read.inside"], "product.2");
    await choose(ptBR["planning.view.filterLevel"], "location.1");
    await choose(ptBR["planning.view.filterCode"], "LOJA-1");
    await choose(ptBR["planning.view.bucket"], "month");
    await press(ptBR["excel.read.do"]);
    await waitFor(() => {
      expect(shown(made.book)[1]?.slice(0, 5)).toEqual([
        "BEB",
        "Bebidas",
        "REF",
        "Refrigerantes",
        3001,
      ]);
    });
    expect(shown(made.book)).toHaveLength(7);
  });

  it("sends each changed cell once, with the reason", async () => {
    const made = open();
    await readPlan(made);
    typeIn(made.book, "BEB", 1200);
    typeIn(made.book, "LIM", 7, 1);
    await press(ptBR["excel.sheet.review"]);
    await button("Enviar 2 mudanças");
    expect(made.api.sent).toHaveLength(0); // checked first

    await press("Enviar 2 mudanças"); // without a reason
    expect(await screen.findByText(ptBR["planning.edit.reasonMissing"])).toBeDefined();
    expect(made.api.sent).toHaveLength(0);

    giveReason("Campanha de verão");
    await press("Enviar 2 mudanças");
    await screen.findByText(ptBR["excel.sheet.refreshed"]);
    expect(made.api.sent.map(({ body }) => body)).toEqual([
      expect.objectContaining({
        operation: "set_total",
        rule: "proportional",
        scope: [{ hierarchy: "product", level: 3, codes: ["BEB"] }],
        first: "2027-01-04",
        last: "2027-01-04",
        value: 1200,
        base_seq: 0,
        reason: "Campanha de verão",
      }),
      expect.objectContaining({ first: "2027-01-11", value: 7, reason: "Campanha de verão" }),
    ]);
    expect(new Set(made.api.sent.map(({ key }) => key)).size).toBe(2);

    // The sheet goes on from the new numbers.
    await press(ptBR["excel.sheet.review"]);
    await screen.findByText(ptBR["excel.sheet.noChanges"]);
  });

  it("repeats a lost request with the same key", async () => {
    const made = open();
    await readPlan(made);
    typeIn(made.book, "BEB", 1200);
    await press(ptBR["excel.sheet.review"]);
    await button("Enviar 1 mudança");
    giveReason("Campanha");
    made.api.lost = true;
    await press("Enviar 1 mudança");
    await screen.findByText(ptBR["planning.edit.unknown"]);
    giveReason("Outro motivo"); // the first one stays: the request is the same
    await press("Enviar 1 mudança");
    await screen.findByText(ptBR["excel.sheet.refreshed"]);
    const [first, second] = made.api.sent;
    expect(made.api.sent).toHaveLength(2);
    expect(second).toEqual(first);
    expect(made.api.edits).toHaveLength(1);
  });

  it("shows no writing without consensus.edit", async () => {
    const api = new PlanApi();
    api.me = meFixture();
    const made = open(standIn.emptyWorkbook(), api);
    await signIn();
    await choose(ptBR["excel.read.plan"], plan.id);
    await press(ptBR["excel.read.do"]);
    await screen.findByText(ptBR["excel.sheet.notAllowed"]);
    typeIn(made.book, "BEB", 1200);
    await press(ptBR["excel.sheet.look"]);
    await button(ptBR["excel.sheet.refresh"]);
    expect(screen.queryByRole("button", { name: ptBR["excel.sheet.review"] })).toBeNull();
    expect(api.previews).toHaveLength(0);
  });

  it("writes nothing to a plan that is no draft", async () => {
    const made = open();
    await readPlan(made);
    typeIn(made.book, "BEB", 1200);
    made.api.made = { ...made.api.made, status: "in_review" };
    await press(ptBR["excel.sheet.review"]);
    await screen.findByText(ptBR["excel.sheet.notDraft"]);
    expect(screen.queryByRole("button", { name: ptBR["excel.sheet.review"] })).toBeNull();
    expect(made.api.previews).toHaveLength(0);
    expect(made.api.sent).toHaveLength(0);
  });

  it("stops when the plan leaves the draft while the changes are checked", async () => {
    const made = open();
    await readPlan(made);
    typeIn(made.book, "BEB", 1200);
    await press(ptBR["excel.sheet.review"]);
    await button("Enviar 1 mudança");
    made.api.made = { ...made.api.made, status: "in_review" };
    giveReason("Campanha");
    await press("Enviar 1 mudança");
    await screen.findByText(ptBR["planning.edit.notDraft"]);
    expect(made.api.edits).toHaveLength(0);
  });

  it("knows the changes of a workbook that was saved and opened again", async () => {
    const made = open();
    await readPlan(made);
    typeIn(made.book, "BEB", 1200);
    const file = JSON.stringify(made.book);
    expect(file).not.toContain(planner.display_name);
    cleanup();
    made.pane.session.close();
    sessionStorage.clear();

    const later = open(JSON.parse(file) as standIn.StandInWorkbook);
    await signIn();
    await press(ptBR["excel.sheet.review"]);
    const change = await line("BEB");
    expect(change.getByText(ptBR["excel.line.read"]).nextElementSibling?.textContent).toBe(
      "1.500,4",
    );
    expect(change.getByText(ptBR["excel.line.new"]).nextElementSibling?.textContent).toBe("1.200");
    expect(later.api.previews).toHaveLength(1);
  });

  it("says beside what is refused in the sheet why it is not sent, and sends the rest", async () => {
    const made = open();
    await readPlan(made);
    typeIn(made.book, "BEB", "");
    typeIn(made.book, "LIM", 9);
    await press(ptBR["excel.sheet.review"]);
    await screen.findByText(ptBR["excel.problem.empty"]);
    await button("Enviar 1 mudança");
  });

  it("sends no more than fifty cells", async () => {
    const made = open();
    await signIn();
    await choose(ptBR["excel.read.plan"], plan.id);
    await choose(ptBR["excel.read.rows"], "channel.1"); // 200 rows
    await press(ptBR["excel.read.do"]);
    await button(ptBR["excel.sheet.review"]);
    for (let place = 1; place <= 51; place += 1) typeIn(made.book, `W-${String(place)}`, 3);
    await press(ptBR["excel.sheet.review"]);
    await screen.findByText(/^51 números mudaram/);
    expect(made.api.previews).toHaveLength(0);
  });

  it("keeps what was typed when the numbers are updated", async () => {
    const made = open();
    await readPlan(made);
    typeIn(made.book, "BEB", 1200);
    made.api.add({ value: 900 });
    made.api.add({
      value: 5,
      scope: [{ hierarchy: "product", level: 3, codes: ["LIM"] }],
    });
    await press(ptBR["excel.sheet.refresh"]);
    await screen.findByText(ptBR["excel.sheet.refreshed"]);
    expect(shown(made.book).map((one) => one[2])).toEqual(["04/01/2027", 1200, 5, 1502.4]);
    // The number it was typed over is still the one they saw.
    await press(ptBR["excel.sheet.review"]);
    const change = await line("BEB");
    await change.findByText(ptBR["excel.conflict"]);
    expect(change.getByText("1.500,4")).toBeDefined();
    expect(change.getByText("900")).toBeDefined();
  });

  it("is usable without seeing it", async () => {
    const made = open();
    expect(await axeViolations()).toEqual([]);
    await readPlan(made);
    made.api.add({ value: 900 });
    typeIn(made.book, "BEB", 1200);
    typeIn(made.book, "LIM", "x");
    await press(ptBR["excel.sheet.review"]);
    await screen.findByLabelText(ptBR["excel.conflict.agree"]);
    expect(await axeViolations()).toEqual([]);
  });

  it("asks to sign in again when the session ends, and leaves the sheet as it is", async () => {
    const made = open();
    await readPlan(made);
    typeIn(made.book, "BEB", 1200);
    made.provider.api = () => new Response(null, { status: 401 });
    fireEvent.click(await button(ptBR["excel.sheet.refresh"]));
    await screen.findByText(ptBR["excel.expired"]);
    expect(shown(made.book)[1]?.[2]).toBe(1200);
  });
});
