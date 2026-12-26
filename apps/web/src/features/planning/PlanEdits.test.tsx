/** Editing a plan inside the app, against an API that keeps the edits, applies them when told to, and refuses as the
 * backend does (`planning/http/edits.py`). Every edit here changes the same numbers as every other. */
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Me } from "../../auth/me";
import { Session } from "../../auth/session";
import { LOCALE_STORAGE_KEY } from "../../i18n/locales";
import { openApp } from "../../test/app";
import { axeViolations } from "../../test/axe";
import { ptBR } from "../../test/intl";
import { apiFor, meFixture } from "../../test/me";
import { fakeProvider, type FakeProvider } from "../../test/provider";
import type { Plan } from "./api";
import type { Edit } from "./edits";
import { answer, plan, planApi, PLAN_ID, type GridQuery } from "./fixtures";
import { FOLLOW_MS } from "./useEdits";

const PAGE = `/plans/${PLAN_ID}`;
const ROOT = `/api/v1/plan-versions/${PLAN_ID}`;
const planner = meFixture({ permissions: ["data.read", "consensus.edit"] });

interface Sent {
  path: string;
  key: string | null;
  body: Record<string, unknown>;
}

let provider: FakeProvider;
let session: Session;
let made: Plan;
let edits: Edit[]; // the oldest first
let sent: Sent[];
let queries: GridQuery[];
/** The codes of the next refusals, by the end of the path. */
let refusals: Record<string, string[]>;
/** The next edit is made, and its answer is lost. */
let lost: boolean;
/** The API applies an edit as it is made. */
let quick: boolean;

const applied = () => {
  const waiting = edits.find((edit) => edit.status === "pending");
  return waiting === undefined ? edits.length : waiting.seq - 1;
};
/** What the first cell of "Bebidas" adds up to: the last total, or what an undo left. */
const total = () =>
  edits
    .filter((edit) => edit.status === "applied")
    .reduce((sum, edit) => sum + (edit.delta ?? 0), 1500.4);

function add(change: Partial<Edit> = {}): Edit {
  const seq = edits.length + 1;
  const edit: Edit = {
    id: `01a2a8bc-0000-7000-8000-0000000001${String(seq).padStart(2, "0")}`,
    seq,
    base_seq: seq - 1,
    operation: "set_total",
    value: 1000,
    undoes: null,
    carried_from: null,
    rule: "proportional",
    reference_periods: null,
    basis: "consensus",
    scope: [{ hierarchy: "product", level: 3, codes: ["BEB"] }],
    first: "2027-01-04",
    last: "2027-01-04",
    demand_type: null,
    reason: "Campanha",
    created_by: "user-2",
    created_at: "2026-12-25T14:03:00Z",
    status: "pending",
    series: null,
    delta: null,
    error_code: null,
    ...change,
  };
  edits.push(edit);
  return edit;
}
function apply(edit: Edit, error?: string) {
  if (error !== undefined) Object.assign(edit, { status: "failed", error_code: error });
  else {
    const delta = edit.operation === "undo" ? edit.value : edit.value - total();
    Object.assign(edit, { delta, series: 10, status: "applied" });
  }
}

const refuse = (code: string, status: number, extra = {}) =>
  Response.json({ code, ...extra }, { status });

async function api(request: Request, me: Me): Promise<Response> {
  const { pathname } = new URL(request.url);
  const path = pathname.slice(ROOT.length);
  if (!pathname.startsWith(ROOT) || request.method === "GET") {
    if (path === "/adjustments" && request.method === "GET")
      return Response.json({ items: [...edits].reverse(), next_cursor: null });
    if (pathname === ROOT) return Response.json(made, { headers: { ETag: '"1"' } });
    return planApi(pathname, made) ?? apiFor(me)(request);
  }
  const body = (await request
    .clone()
    .json()
    .catch(() => ({}))) as Record<string, unknown>;
  const refusal = refusals[path.split(/[/:]/).at(-1) ?? ""]?.shift();
  if (refusal === "unreachable") throw new TypeError("no network");
  if (refusal !== undefined) return refuse(refusal, 409);
  if (path === "/grid:query") {
    const query = body as unknown as GridQuery;
    queries.push(query);
    const found = answer(query);
    const rows = found.rows.map((row) =>
      row.code === "BEB" ? { ...row, consensus: [total(), ...row.values.slice(1)] } : row,
    );
    return Response.json({ ...found, rows, seq: applied(), pending: applied() < edits.length });
  }
  if (path === ":submit") {
    made = { ...made, status: "in_review" };
    return Response.json(made);
  }
  const key = request.headers.get("Idempotency-Key");
  const again = sent.some((one) => one.key !== null && one.key === key);
  sent.push({ path, key, body });
  if (made.status !== "draft") return refuse("plan_version_wrong_state", 409);
  if (path === "/adjustments:preview")
    return Response.json({
      seq: applied(),
      before: total(),
      after: body.value,
      statistical: 1500.4,
      basis: "consensus",
      series: 12,
      series_changed: 10,
      series_at_zero: 2,
      series_from_zero: 0,
      series_to_zero: 0,
      others: [...edits].reverse(),
    });
  if (again) return Response.json({ ...edits.at(-1), unseen: [] }, { status: 202 });
  const undo = /^\/adjustments\/(.+):undo$/.exec(path);
  let edit: Edit;
  if (undo !== null) {
    const target = edits.find(({ id }) => id === undo[1]);
    if (target === undefined) return refuse("adjustment_not_found", 404);
    const above = edits.filter(({ seq, status }) => seq > target.seq && status !== "failed");
    if (above.length > 0)
      return refuse("adjustment_built_on", 409, { adjustments: above.reverse() });
    edit = add({ operation: "undo", undoes: target.seq, value: -(target.delta ?? 0) });
  } else {
    if (edits.some(({ seq, status }) => seq > Number(body.base_seq) && status !== "failed"))
      return refuse("adjustment_stale", 409, { current: total(), seq: applied(), adjustments: [] });
    edit = add({ value: Number(body.value) });
  }
  Object.assign(edit, { created_by: me.user_id, reason: body.reason });
  if (quick) apply(edit);
  if (lost) {
    lost = false;
    throw new TypeError("the answer was lost");
  }
  return Response.json({ ...edit, unseen: [] }, { status: 202 });
}

function open(path = PAGE, me = planner) {
  provider.api = (request) => api(request, me);
  return openApp(path, session);
}

const grid = () => screen.getByRole("treegrid");
const press = (key: string) => fireEvent.keyDown(grid(), { key });
/** Goes to the first number of the first row, and types there. */
async function type(text: string) {
  await screen.findByRole("row", { name: /Bebidas/ });
  act(() => {
    grid().focus();
  });
  press("End");
  press("ArrowLeft");
  press("F2");
  const field = await screen.findByRole("textbox");
  fireEvent.change(field, { target: { value: text } });
  fireEvent.keyDown(field, { key: "Enter" });
}
const dialog = () => screen.findByRole("dialog");
const fact = (name: string) =>
  within(screen.getByRole("dialog")).getByText(name).nextElementSibling?.textContent;
/** Once the preview is here. */
const checked = async () => {
  await within(await dialog()).findByText(ptBR["planning.edit.before"]);
};
function send(reason: string, action = ptBR["planning.edit.confirm"]) {
  const form = within(screen.getByRole("dialog"));
  fireEvent.change(form.getByRole("textbox"), { target: { value: reason } });
  fireEvent.click(form.getByRole("button", { name: action }));
}
const closed = () =>
  waitFor(() => {
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });
const edited = () => sent.filter(({ path }) => path === "/adjustments");
const previews = () => sent.filter(({ path }) => path === "/adjustments:preview");
const list = () => within(screen.getByRole("region", { name: ptBR["planning.edits.title"] }));
const said = (id: keyof typeof ptBR) => screen.findByText(ptBR[id], {}, { timeout: 4000 });

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  provider = fakeProvider();
  session = new Session();
  made = plan;
  edits = [];
  sent = [];
  queries = [];
  refusals = {};
  lost = false;
  quick = true;
  // jsdom has no layout: without a size, nothing is on screen.
  vi.spyOn(Element.prototype, "clientHeight", "get").mockReturnValue(600);
  vi.spyOn(Element.prototype, "clientWidth", "get").mockReturnValue(1200);
});

afterEach(() => {
  cleanup();
  session.close();
  localStorage.clear();
  vi.restoreAllMocks();
});

describe("editing a cell", () => {
  it("previews a cell at any level before it is changed", async () => {
    open();
    await type("72.000");
    await checked();
    expect(screen.getByRole("dialog")).toHaveAccessibleDescription(
      "Bebidas, 04/01/2027: novo total de 72.000.",
    );
    expect(fact(ptBR["planning.edit.before"])).toBe("1.500,4");
    expect(fact(ptBR["planning.edit.after"])).toBe("72.000");
    expect(fact(ptBR["planning.edit.changing"])).toBe("10");
    expect(fact(ptBR["planning.edit.atZero"])).toBe("2");
    expect(edited()).toEqual([]); // nothing yet
    expect(await axeViolations()).toEqual([]);

    send("Carnaval");
    await closed();
    expect(edited()[0]?.body).toEqual({
      operation: "set_total",
      rule: "proportional",
      value: 72000,
      scope: [{ hierarchy: "product", level: 3, codes: ["BEB"] }],
      first: "2027-01-04",
      last: "2027-01-04",
      base_seq: 0,
      reason: "Carnaval",
    });
    await said("planning.edits.isApplied");
    expect(within(grid()).getByText("72.000")).toBeInTheDocument();
  });

  it("sends the filters and the dates of the view, and says that they narrow it", async () => {
    const search = new URLSearchParams({
      bucket: "month",
      first: "2027-01-04",
      filters: JSON.stringify({ "location.2": ["SP"] }),
    });
    open(`${PAGE}?${search.toString()}`);
    await screen.findByRole("row", { name: /Bebidas/ });
    fireEvent.click(within(screen.getByRole("row", { name: /Bebidas/ })).getByText("1.500"));
    fireEvent.doubleClick(within(screen.getByRole("row", { name: /Bebidas/ })).getByText("1.500"));
    const field = await screen.findByRole("textbox");
    fireEvent.change(field, { target: { value: "10" } });
    fireEvent.keyDown(field, { key: "Enter" });
    await checked();
    expect(screen.getByText(ptBR["planning.edit.narrowed"])).toBeInTheDocument();
    expect(previews()[0]?.body).toMatchObject({
      scope: [{ codes: ["BEB"] }, { hierarchy: "location", level: 2, codes: ["SP"] }],
      first: "2027-01-04",
      last: "2027-01-31",
    });
  });

  it("asks for a reason, and for a number", async () => {
    open();
    await type("1.5");
    expect(await screen.findByRole("alert")).toHaveTextContent("1.234,5");
    const field = screen.getByRole("textbox");
    expect(field).toBeInvalid();
    expect(previews()).toEqual([]);
    fireEvent.change(field, { target: { value: "15" } });
    fireEvent.keyDown(field, { key: "Enter" });
    await checked();
    send("  ");
    expect(screen.getByText(ptBR["planning.edit.reasonMissing"])).toBeInTheDocument();
    expect(edited()).toEqual([]);
  });

  it("says why a preview is refused", async () => {
    refusals.preview = ["nothing_to_spread"];
    open();
    await type("5");
    await said("planning.error.nothing_to_spread");
    expect(screen.getByRole("button", { name: ptBR["planning.edit.confirm"] })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.retry"] }));
    await checked();
  });
});

describe("two people at once", () => {
  it("shows what changed meanwhile and asks again", async () => {
    open();
    await type("72000");
    await checked();
    apply(add({ value: 9000, reason: "Novo cliente" })); // someone else, after the preview
    send("Carnaval");
    const warning = await said("planning.edit.stale");
    await waitFor(() => {
      expect(warning).toHaveFocus(); // Enter again confirms nothing
    });
    expect(fact(ptBR["planning.edit.saw"])).toBe("1.500,4");
    expect(fact(ptBR["planning.edit.before"])).toBe("9.000");
    const shown = within(screen.getByRole("dialog"));
    expect(shown.getByText(/outra pessoa: Total de 9.000.*Novo cliente/)).toBeInTheDocument();
    expect(shown.getByRole("textbox")).toHaveValue("Carnaval");
    expect(edited()).toHaveLength(1);
    expect(edits).toHaveLength(1); // nothing was overwritten
    expect(await axeViolations()).toEqual([]);

    fireEvent.click(shown.getByRole("button", { name: ptBR["planning.edit.confirmOver"] }));
    await closed();
    expect(edited().map(({ body }) => body.base_seq)).toEqual([0, 1]);
    expect(new Set(edited().map(({ key }) => key)).size).toBe(2);
  });

  it("says that the numbers changed since the page read them", async () => {
    open();
    await screen.findByRole("row", { name: /Bebidas/ });
    await screen.findByText(ptBR["planning.noEdits"]);
    apply(add({ value: 9000 }));
    await type("72000");
    await said("planning.edit.behind");
    expect(fact(ptBR["planning.edit.saw"])).toBe("1.500,4");
    expect(fact(ptBR["planning.edit.before"])).toBe("9.000");
  });

  it("never confirms over an edit still being applied", async () => {
    open();
    await screen.findByRole("row", { name: /Bebidas/ });
    await screen.findByText(ptBR["planning.noEdits"]);
    const other = add({ value: 9000 });
    await type("72000");
    await said("planning.edit.waiting");
    send("Carnaval", ptBR["planning.edit.confirmOver"]);
    expect(edited()).toEqual([]);
    apply(other);
    await waitFor(
      () => {
        expect(screen.queryByText(ptBR["planning.edit.waiting"])).not.toBeInTheDocument();
        expect(fact(ptBR["planning.edit.before"])).toBe("9.000");
      },
      { timeout: 4000 },
    );
    expect(previews()).toHaveLength(2);
    await waitFor(() => {
      expect(screen.getByText(ptBR["planning.edit.behind"])).toHaveFocus(); // not the reason
    });
    send("Carnaval", ptBR["planning.edit.confirmOver"]);
    await closed();
    expect(edited()[0]?.body.base_seq).toBe(1);
  });

  it("repeats a lost request with the same key and the same reason", async () => {
    lost = true;
    open();
    await type("72000");
    await checked();
    send("Carnaval");
    await said("planning.edit.unknown");
    expect(within(screen.getByRole("dialog")).getByRole("textbox")).toHaveAttribute("readonly");
    fireEvent.click(screen.getByRole("button", { name: ptBR["planning.edit.confirm"] }));
    await closed();
    expect(edits).toHaveLength(1);
    const [first, second] = edited();
    expect(first).toEqual(second);
    expect(first?.key).toBeTruthy();
  });
});

describe("an answer that does not come", () => {
  it("counts a fault of the service as one", async () => {
    open();
    await type("72000");
    await checked();
    refusals.adjustments = ["internal_error"];
    send("Carnaval");
    await said("planning.edit.unknown");
    expect(within(screen.getByRole("dialog")).getByRole("textbox")).toHaveAttribute("readonly");
  });

  it("does not say that an edit was refused when the plan was submitted since", async () => {
    lost = true;
    open();
    await type("72000");
    await checked();
    send("Carnaval");
    await said("planning.edit.unknown");
    made = { ...plan, status: "in_review" };
    fireEvent.click(screen.getByRole("button", { name: ptBR["planning.edit.confirm"] }));
    await said("planning.edit.gone");
    expect(edits).toHaveLength(1);
  });
});

describe("the edits of a plan", () => {
  it("lists the edits with date, reason and state", async () => {
    apply(add({ value: 9000, reason: "Novo cliente" }));
    apply(add({ created_by: "user-1", reason: "Teste" }), "nothing_to_spread");
    quick = false;
    add({ operation: "scale", value: 1.1, scope: [], last: "2027-01-11" });
    open(PAGE, meFixture()); // who only reads
    await screen.findByRole("region", { name: ptBR["planning.edits.title"] });
    const row = (name: string) => list().findByRole("row", { name: new RegExp(`^${name} `) });
    const first = await row("1");
    expect(first).toHaveTextContent(/25\/12\/2026.*outra pessoa/);
    expect(first).toHaveTextContent("Total de 9.000");
    expect(first).toHaveTextContent("Produto: Categoria BEB; 04/01/2027");
    expect(first).toHaveTextContent("Novo cliente");
    expect(first).toHaveTextContent("Aplicado+7.499,6 em 10 séries");
    expect(await row("2")).toHaveTextContent(/você.*Teste.*Recusado/);
    expect(await row("3")).toHaveTextContent(/Multiplicado por 1,1Plano inteiro.*Sendo aplicado/);
    expect(await axeViolations()).toEqual([]);
  });

  it("undoes an edit, and gives the numbers of before back", async () => {
    apply(add({ value: 9000 }));
    open();
    await waitFor(() => {
      expect(within(grid()).getByText("9.000")).toBeInTheDocument();
    });
    fireEvent.click(await screen.findByRole("button", { name: "Desfazer o ajuste 1" }));
    await dialog();
    expect(await axeViolations()).toEqual([]);
    send("Engano", ptBR["planning.undo.confirm"]);
    await closed();
    await said("planning.edits.isUndone");
    expect(sent.at(-1)?.body).toEqual({ reason: "Engano" });
    expect(sent.at(-1)?.key).toBeTruthy();
    expect(within(grid()).getByText("1.500")).toBeInTheDocument();
    expect(list().getByText(ptBR["planning.edits.undone"])).toBeInTheDocument();
    // Its button is gone, and the undo has one.
    expect(screen.queryByRole("button", { name: "Desfazer o ajuste 1" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Desfazer o ajuste 2" })).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByRole("region", { name: ptBR["planning.edits.title"] })).toHaveFocus();
    });
  });

  it("says that an edit is undone only once it is", async () => {
    quick = false;
    apply(add({ value: 9000 }));
    open();
    fireEvent.click(await screen.findByRole("button", { name: "Desfazer o ajuste 1" }));
    await dialog();
    send("Engano", ptBR["planning.undo.confirm"]);
    await closed();
    await said("planning.edits.isPending");
    expect(list().getByText(ptBR["planning.edits.applied"])).toBeInTheDocument();
    expect(list().queryByText(ptBR["planning.edits.undone"])).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Desfazer o ajuste/ })).not.toBeInTheDocument();
  });

  it("says which edits to undo first", async () => {
    apply(add({ value: 9000 }));
    apply(add({ value: 7000, reason: "Corte" }));
    open();
    const button = await screen.findByRole("button", { name: "Desfazer o ajuste 1" });
    fireEvent.click(button);
    await dialog();
    send("Engano", ptBR["planning.undo.confirm"]);
    await said("planning.error.adjustment_built_on");
    const shown = within(screen.getByRole("dialog"));
    expect(shown.getByText(/Ajuste 2.*Total de 7.000.*Corte/)).toBeInTheDocument();
    expect(edits).toHaveLength(2);
    const [close] = shown.getAllByRole("button", { name: ptBR["common.close"] });
    if (close) fireEvent.click(close);
    await waitFor(() => {
      expect(button).toHaveFocus();
    });
  });
});

describe("who may edit", () => {
  const nothingToEdit = async () => {
    await screen.findByRole("row", { name: /Bebidas/ });
    await list().findByRole("row", { name: /^1 / });
    press("End");
    press("Enter");
    press("5");
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    expect(grid()).toHaveAttribute("aria-readonly", "true");
    expect(screen.queryByText(ptBR["planning.edit.hint"])).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Desfazer/ })).not.toBeInTheDocument();
  };

  it("shows no editing without the permission", async () => {
    apply(add());
    open(PAGE, meFixture());
    await nothingToEdit();
  });

  it.each(["in_review", "published", "superseded", "frozen"])(
    "shows no editing outside a draft: %s",
    async (status) => {
      apply(add());
      made = { ...plan, status };
      open();
      await nothingToEdit();
    },
  );

  it("stops editing when the plan is submitted", async () => {
    apply(add());
    open();
    await screen.findByRole("button", { name: "Desfazer o ajuste 1" });
    fireEvent.click(screen.getByRole("button", { name: ptBR["planning.move.submit"] }));
    fireEvent.click(await screen.findByRole("button", { name: ptBR["planning.confirm.submit"] }));
    await said("planning.moved.submit");
    await nothingToEdit();
  });

  it("says that someone else submitted the plan, and stops editing", async () => {
    open();
    await type("72000");
    await checked();
    made = { ...plan, status: "in_review" };
    send("Carnaval");
    await said("planning.edit.notDraft");
    await waitFor(() => {
      expect(document.querySelector('[role="treegrid"]')).toHaveAttribute("aria-readonly", "true");
    });
  });
});

describe("by keyboard, and what is said", () => {
  it("edits by keyboard and gives the focus back to the cell", async () => {
    open();
    await screen.findByRole("row", { name: /Bebidas/ });
    act(() => {
      grid().focus();
    });
    press("End");
    press("7"); // starts with the digit
    const field = await screen.findByRole("textbox");
    expect(field).toHaveFocus();
    expect(field).toHaveValue("7");
    expect(field).toHaveAccessibleName("Novo total de Bebidas, 11/01/2027");
    fireEvent.keyDown(field, { key: "ArrowLeft" }); // moves in the text, not in the grid
    expect(field).toBeInTheDocument();
    fireEvent.keyDown(field, { key: "Escape" });
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    expect(grid()).toHaveFocus();

    press("Enter");
    const again = await screen.findByRole("textbox");
    expect(again).toHaveValue("0,05");
    fireEvent.keyDown(again, { key: "Enter" }); // the same number: nothing to ask
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    press("8");
    fireEvent.keyDown(await screen.findByRole("textbox"), { key: "Enter" });
    await checked();
    await waitFor(() => {
      expect(within(screen.getByRole("dialog")).getByRole("textbox")).toHaveFocus();
    });
    fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
    await closed();
    await waitFor(() => {
      expect(grid()).toHaveFocus();
    });
    expect(edited()).toEqual([]);
  });

  it("says that an edit is pending, applied or refused", async () => {
    quick = false;
    open();
    await type("72000");
    await checked();
    send("Carnaval");
    await closed();
    expect(await said("planning.edits.isPending")).toHaveAttribute("role", "status");
    expect(list().getByText(ptBR["planning.edits.pending"])).toBeInTheDocument();
    expect(within(grid()).getByText("1.500")).toBeInTheDocument(); // not before it is there
    expect(await axeViolations()).toEqual([]);
    const [first] = edits;
    if (first) apply(first);
    await said("planning.edits.isApplied");
    expect(within(grid()).getByText("72.000")).toBeInTheDocument();

    await type("5");
    await checked();
    send("Corte");
    await closed();
    await said("planning.edits.isPending");
    const [, second] = edits;
    if (second) apply(second, "nothing_to_spread");
    const alert = await screen.findByRole("alert", {}, { timeout: 4000 });
    expect(alert).toHaveTextContent("O ajuste 2 foi recusado, e nada mudou.");
    expect(within(grid()).getByText("72.000")).toBeInTheDocument();
  });

  it("keeps the numbers, the open rows and the place while it reads again", async () => {
    quick = false;
    open();
    fireEvent.click(await screen.findByRole("button", { name: "Abrir Bebidas" }));
    await screen.findByRole("row", { name: /Refrigerantes/ });
    await type("72000");
    await checked();
    send("Carnaval");
    await closed();
    const place = grid().getAttribute("aria-activedescendant");
    let release = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    const next = provider.api;
    provider.api = async (request) => {
      if (request.url.endsWith("grid:query") && (await request.clone().text()).includes('"BEB"'))
        await held; // the rows inside come later than the others
      return next(request);
    };
    const asked = queries.length;
    const [first] = edits;
    if (first) apply(first);
    await said("planning.edits.isReading");
    await waitFor(() => {
      expect(queries).toHaveLength(asked + 1);
    });
    expect(screen.getByRole("row", { name: /Refrigerantes/ })).toBeInTheDocument();
    expect(within(grid()).queryByText("72.000")).not.toBeInTheDocument(); // all at once
    release();
    await said("planning.edits.isApplied");
    expect(within(grid()).getByText("72.000")).toBeInTheDocument();
    expect(screen.getByRole("row", { name: /Refrigerantes/ })).toBeInTheDocument();
    expect(grid()).toHaveAttribute("aria-activedescendant", place);
    expect(queries).toHaveLength(asked + 2);
  });

  it("stops asking after five minutes, and goes on when a person asks", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const slow = add();
      open();
      await said("planning.edits.isPending");
      let reads = 0;
      const next = provider.api;
      provider.api = (request) => {
        if (request.url.endsWith("/adjustments")) reads += 1;
        return next(request);
      };
      await act(() => vi.advanceTimersByTimeAsync(FOLLOW_MS + 10_000));
      await said("planning.edits.isSlow");
      reads = 0;
      await act(() => vi.advanceTimersByTimeAsync(60_000));
      expect(reads).toBe(0);
      apply(slow);
      fireEvent.click(screen.getByRole("button", { name: ptBR["planning.edits.look"] }));
      await waitFor(() => {
        expect(within(grid()).getByText("1.000")).toBeInTheDocument();
      });
      expect(screen.queryByText(ptBR["planning.edits.isSlow"])).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("says that the numbers are old when they cannot be read again", async () => {
    open();
    await type("72000");
    await checked();
    refusals.query = ["serving_unavailable"];
    send("Carnaval");
    await closed();
    const alert = await screen.findByRole("alert", {}, { timeout: 4000 });
    expect(alert).toHaveTextContent(ptBR["planning.edits.oldNumbers"]);
    expect(screen.queryByText(ptBR["planning.edits.isApplied"])).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.retry"] }));
    await said("planning.edits.isApplied");
    expect(within(grid()).getByText("72.000")).toBeInTheDocument();
  });
});
