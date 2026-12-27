/** The comments of a plan inside the app, against an API that keeps them and refuses as the backend does
 * (`planning/http/comments.py`). */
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
import type { Comment } from "./comments";
import type { Cell, Edit } from "./edits";
import { answer, planApi, PLAN_ID, type GridQuery } from "./fixtures";

const PAGE = `/plans/${PLAN_ID}`;
const ROOT = `/api/v1/plan-versions/${PLAN_ID}`;
const writer = meFixture({ permissions: ["data.read", "comments.write"] });
const viewer = meFixture({ permissions: ["data.read"] });
const admin = meFixture({ permissions: ["data.read", "users.manage"] });
const eu = { user_id: "user-1", email: "eu@acme.com" };
const ana = { user_id: "user-2", email: "ana@acme.com" };
const andre = { user_id: "user-3", email: "andre@acme.com" };

const BEB: Cell["scope"] = [{ hierarchy: "product", level: 3, codes: ["BEB"] }];
const [WEEK_1, WEEK_2] = ["2027-01-04", "2027-01-11"];

const edit: Edit = {
  id: "01a2a8bc-0000-7000-8000-000000000101",
  seq: 1,
  base_seq: 0,
  operation: "set_total",
  value: 2000,
  undoes: null,
  carried_from: null,
  rule: "proportional",
  reference_periods: null,
  basis: "consensus",
  scope: [{ hierarchy: "product", level: 3, codes: ["BEB"] }],
  first: WEEK_1,
  last: WEEK_1,
  demand_type: null,
  reason: "Promoção",
  created_by: "user-2",
  created_at: "2026-12-25T14:03:00Z",
  status: "applied",
  series: 12,
  delta: 500,
  error_code: null,
};

interface Sent {
  key: string | null;
  body: {
    text: string;
    mentions: string[];
    cell?: Cell;
    adjustment_id?: string;
    reply_to?: string;
  };
}

let provider: FakeProvider;
let session: Session;
let comments: Comment[]; // the oldest first
/** How many were ever written: an id is not used again after a deletion. */
let written: number;
let sent: Sent[];
/** The paths that were asked for, after the plan's own, with what was asked of `people`. */
let asked: string[];
/** The refusals to come, by the end of the path; "lost": it is done, and its answer is lost. */
let refusals: Record<string, string[] | undefined>;
/** The replies come in pages of this many. */
let pageSize: number;
/** The numbers come only once this is done. */
let held: Promise<void> | undefined;

const idOf = (n: number) => `01a2a8bc-0000-7000-8000-0000000002${String(n).padStart(2, "0")}`;

function add(change: Partial<Comment> = {}): Comment {
  written += 1;
  const comment: Comment = {
    id: idOf(written),
    text: "O pedido da rede entrou aqui.",
    mentions: [],
    author: ana,
    created_at: "2026-12-26T14:03:00Z",
    cell:
      change.reply_to === undefined && change.adjustment_id === undefined
        ? {
            scope: [{ hierarchy: "product", level: 3, codes: ["BEB"] }],
            first: WEEK_1,
            last: WEEK_1,
            demand_type: null,
          }
        : null,
    adjustment_id: null,
    reply_to: null,
    replies: 0,
    ...change,
  };
  comments.push(comment);
  return comment;
}

/** As the backend: the place stays, without its text, while something replies to it. */
function remove(one: Comment) {
  one.text = null;
  one.mentions = [];
  const replied = (id: string) => comments.some(({ reply_to: root }) => root === id);
  comments = comments.filter((other) => other !== one || replied(one.id));
  comments = comments.filter(({ id, text }) => text !== null || replied(id));
}

const read = (comment: Comment): Comment => ({
  ...comment,
  replies: comments.filter(({ reply_to: root }) => root === comment.id).length,
});
const scopeKey = (scope: Cell["scope"]) =>
  JSON.stringify(scope.map(({ hierarchy, level, codes }) => [hierarchy, level, codes]));
const meets = (comment: Comment, first: string, last: string) =>
  comment.cell !== null && comment.cell.first <= last && comment.cell.last >= first;

function write({ body }: Sent) {
  const { text, mentions, cell, adjustment_id, reply_to } = body;
  return add({
    text,
    mentions: mentions.map((id, place) => ({
      place: place + 1,
      ...([ana, andre].find(({ user_id }) => user_id === id) ?? { user_id: id, email: null }),
    })),
    author: eu,
    ...(cell === undefined
      ? { adjustment_id, reply_to }
      : {
          cell: {
            scope: cell.scope.map((one) => ({ ...one })),
            first: cell.first ?? WEEK_1,
            last: cell.last ?? WEEK_2,
            demand_type: null,
          },
        }),
  });
}

async function api(request: Request, me: Me): Promise<Response> {
  const { pathname, searchParams } = new URL(request.url);
  const path = pathname.slice(ROOT.length);
  if (!pathname.startsWith(ROOT)) return planApi(pathname) ?? apiFor(me)(request);
  const search = searchParams.get("q");
  asked.push(search === null ? path : `${path} ${search}`);
  const refusal = refusals[path]?.shift();
  if (refusal !== undefined && refusal !== "lost")
    return Response.json(
      { code: refusal },
      { status: { comment_not_found: 404, forbidden: 403 }[refusal] ?? 409 },
    );
  if (path === "/adjustments") return Response.json({ items: [edit], next_cursor: null });
  if (path === "/people")
    return Response.json({
      items: [ana, andre].filter(({ email }) => email.startsWith(search ?? "")),
    });
  const [, id, replies] = /^\/comments\/([^/]+)(\/replies)?$/.exec(path) ?? [];
  if (replies !== undefined) {
    const all = comments.filter(({ reply_to: root }) => root === id);
    const from = Number(searchParams.get("cursor") ?? 0);
    const to = from + pageSize;
    return Response.json({
      items: all.slice(from, to),
      next_cursor: to < all.length ? String(to) : null,
    });
  }
  if (id !== undefined) {
    const one = comments.find((comment) => comment.id === id);
    if (one === undefined || (request.method === "DELETE" && one.text === null))
      return Response.json({ code: "comment_not_found" }, { status: 404 });
    if (request.method === "DELETE") {
      if (one.author.user_id !== me.user_id && !me.permissions.includes("users.manage"))
        return Response.json({ code: "forbidden" }, { status: 403 });
      remove(one);
      if (refusal === "lost") throw new TypeError("the answer was lost");
      return new Response(null, { status: 204 });
    }
    return Response.json(read(one));
  }
  if (request.method === "GET") return planApi(pathname) ?? apiFor(me)(request);
  const body = (await request.clone().json()) as unknown;
  if (path === "/grid:query") {
    await held;
    return Response.json(answer(body as GridQuery));
  }
  if (path === "/grid:comments") {
    const query = body as GridQuery & { codes: (string | null)[] };
    const { periods } = answer(query);
    const level = query.rows[query.parents.length];
    const rows = query.codes.flatMap((code) => {
      const scope = scopeKey(level === undefined ? [] : [{ ...level, codes: [code] }]);
      const counts = periods.map(
        (start) =>
          comments.filter(
            (one) =>
              one.cell !== null && scopeKey(one.cell.scope) === scope && meets(one, start, start),
          ).length,
      );
      return counts.some((count) => count > 0) ? [{ code, comments: counts }] : [];
    });
    return Response.json({ periods, rows });
  }
  if (path === "/comments:query") {
    const { cell, adjustment_id: on } = body as { cell?: Cell; adjustment_id?: string };
    const items = comments.filter((one) =>
      cell === undefined
        ? one.adjustment_id === on
        : one.cell !== null &&
          scopeKey(one.cell.scope) === scopeKey(cell.scope) &&
          meets(one, cell.first ?? WEEK_1, cell.last ?? WEEK_2),
    );
    return Response.json({ items: items.map(read).reverse(), next_cursor: null });
  }
  if (path === "/comments") {
    const one: Sent = {
      key: request.headers.get("Idempotency-Key"),
      body: body as Sent["body"],
    };
    const before = sent.findIndex(({ key }) => key === one.key);
    sent.push(one);
    const made = before >= 0 ? comments.at(-1) : write(one);
    if (refusal === "lost") throw new TypeError("the answer was lost");
    return Response.json({ id: made?.id }, { status: 201 });
  }
  throw new Error(`not in this API: ${request.method} ${path}`);
}

function open(path = PAGE, me = writer) {
  provider.api = (request) => api(request, me);
  return openApp(path, session);
}

const grid = () => screen.getByRole("treegrid");
const press = (key: string, more = {}) => fireEvent.keyDown(grid(), { key, ...more });
/** The first number of the first row, "Bebidas" in the week of 4 January. */
async function goToCell() {
  await screen.findByRole("row", { name: /Bebidas/ });
  act(() => {
    grid().focus();
  });
  press("End");
  press("ArrowLeft");
}
const panel = () => screen.findByRole("dialog", { name: ptBR["planning.comment.title"] });
const inPanel = async () => within(await panel());
async function openCell() {
  await goToCell();
  press("c");
  return inPanel();
}
const field = async (name = ptBR["planning.comment.yours"]) =>
  (await inPanel()).findByRole<HTMLTextAreaElement>("textbox", { name });
/** Types at the end of what is there. */
function type(into: HTMLTextAreaElement, text: string) {
  fireEvent.change(into, { target: { value: into.value + text } });
}
const bar = () => screen.getByRole("group", { name: ptBR["planning.lock.bar"] });
const cellOfRow = (name: RegExp, place: number) =>
  within(screen.getByRole("row", { name })).getAllByRole("gridcell")[place];

beforeEach(() => {
  provider = fakeProvider();
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  session = new Session();
  comments = [];
  written = 0;
  sent = [];
  asked = [];
  refusals = {};
  pageSize = 50;
  held = undefined;
  // jsdom has no layout: without a size, nothing is on screen.
  vi.spyOn(Element.prototype, "clientHeight", "get").mockReturnValue(600);
  vi.spyOn(Element.prototype, "clientWidth", "get").mockReturnValue(1200);
  Element.prototype.scrollIntoView = vi.fn();
});

afterEach(() => {
  cleanup();
  session.close();
  localStorage.clear();
  vi.restoreAllMocks();
});

describe("the panel", () => {
  it("shows the comments of a cell, and their replies", async () => {
    const thread = add({ text: "Veja @[1]", mentions: [{ place: 1, ...andre }] });
    add({ text: "Já vi.", reply_to: thread.id, author: andre });
    add({
      text: "De outra semana",
      cell: { ...thread.cell, first: WEEK_2, last: WEEK_2 } as never,
    });
    open();
    const shown = await openCell();
    expect(await panel()).toHaveAccessibleDescription("Bebidas, 04/01/2027");
    const said = await shown.findByRole("article", { name: /^ana@acme\.com/ });
    expect(said).toHaveTextContent("Veja @andre@acme.com");
    expect(shown.queryByText("De outra semana")).not.toBeInTheDocument();
    expect(shown.queryByText("Já vi.")).not.toBeInTheDocument();
    fireEvent.click(shown.getByRole("button", { name: "1 resposta" }));
    expect(await shown.findByText("Já vi.")).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
  });

  it("writes on a cell, on a whole row and on an edit", async () => {
    open();
    await openCell();
    type(await field(), "Na célula");
    fireEvent.click((await inPanel()).getByRole("button", { name: ptBR["planning.comment.send"] }));
    expect(await (await inPanel()).findByText("Na célula")).toBeInTheDocument();
    expect(await field()).toHaveValue("");

    press("Home");
    press("C"); // with the caps lock
    await waitFor(async () => {
      expect(await panel()).toHaveAccessibleDescription("Bebidas, 04/01/2027 a 11/01/2027");
    });
    await act(() => new Promise((done) => setTimeout(done, 20))); // the panel of the cell has gone
    expect(await field()).toHaveFocus();
    type(await field(), "Na linha");
    fireEvent.keyDown(await field(), { key: "Enter", ctrlKey: true });
    expect(await (await inPanel()).findByText("Na linha")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Comentários do ajuste 1" }));
    await waitFor(async () => {
      expect(await panel()).toHaveAccessibleDescription(/^Ajuste 1: .*BEB/);
    });
    type(await field(), "No ajuste");
    fireEvent.keyDown(await field(), { key: "Enter", ctrlKey: true });
    expect(await (await inPanel()).findByText("No ajuste")).toBeInTheDocument();

    expect(sent.map(({ body }) => body)).toEqual([
      {
        text: "Na célula",
        mentions: [],
        cell: expect.objectContaining({ scope: BEB, first: WEEK_1, last: WEEK_1 }) as Cell,
      },
      { text: "Na linha", mentions: [], cell: { scope: BEB } },
      { text: "No ajuste", mentions: [], adjustment_id: edit.id },
    ]);
  });

  it("replies to a comment", async () => {
    const thread = add();
    open();
    const shown = await openCell();
    fireEvent.click(await shown.findByRole("button", { name: ptBR["planning.comment.reply"] }));
    const reply = await field(ptBR["planning.comment.yourReply"]);
    expect(reply).toHaveFocus();
    type(reply, "Combinado");
    fireEvent.keyDown(reply, { key: "Enter", ctrlKey: true });
    expect(await shown.findByText("Combinado")).toBeInTheDocument();
    expect(shown.getAllByText("Combinado")).toHaveLength(1);
    expect(shown.getByRole("button", { name: "1 resposta" })).toHaveAttribute(
      "aria-expanded",
      "true",
    );
    expect(sent[0]?.body).toEqual({ text: "Combinado", mentions: [], reply_to: thread.id });
  });

  it("only reads without the permission to write", async () => {
    add();
    open(PAGE, viewer);
    const shown = await openCell();
    expect(await shown.findByText("O pedido da rede entrou aqui.")).toBeInTheDocument();
    expect(shown.queryByRole("textbox")).not.toBeInTheDocument();
    expect(
      shown.queryByRole("button", { name: ptBR["planning.comment.reply"] }),
    ).not.toBeInTheDocument();
  });

  it("shows the place of a deleted comment, which takes no reply", async () => {
    const thread = add({ text: null });
    add({ text: "Resposta", reply_to: thread.id });
    open();
    const shown = await openCell();
    expect(await shown.findByText(ptBR["planning.comment.deleted"])).toBeInTheDocument();
    expect(
      shown.queryByRole("button", { name: ptBR["planning.comment.reply"] }),
    ).not.toBeInTheDocument();
  });

  it("sends a comment once when its answer was lost", async () => {
    refusals["/comments"] = ["lost"];
    open();
    const shown = await openCell();
    type(await field(), "Uma vez só");
    fireEvent.keyDown(await field(), { key: "Enter", ctrlKey: true });
    expect(await shown.findByText(ptBR["planning.comment.unknown"])).toBeInTheDocument();
    fireEvent.keyDown(await field(), { key: "Enter", ctrlKey: true });
    await waitFor(async () => {
      expect(await field()).toHaveValue("");
    });
    expect(sent).toHaveLength(2);
    expect(sent[1]?.key).toBe(sent[0]?.key);
    expect(shown.getAllByText("Uma vez só")).toHaveLength(1);
  });

  it("sends it once also when the panel was closed in between", async () => {
    refusals["/comments"] = ["lost"];
    open();
    const shown = await openCell();
    type(await field(), "Uma vez só");
    fireEvent.keyDown(await field(), { key: "Enter", ctrlKey: true });
    await shown.findByText(ptBR["planning.comment.unknown"]);
    fireEvent.keyDown(await field(), { key: "Escape" });
    press("c");
    expect(await field()).toHaveValue("Uma vez só");
    fireEvent.keyDown(await field(), { key: "Enter", ctrlKey: true });
    await waitFor(async () => {
      expect(await field()).toHaveValue("");
    });
    expect(sent).toHaveLength(2);
    expect(sent[1]?.key).toBe(sent[0]?.key);
    expect((await inPanel()).getAllByText("Uma vez só")).toHaveLength(1);
  });

  it("gives the focus back to what opened it", async () => {
    add();
    open();
    await goToCell();
    const button = screen.getByRole("button", { name: "Comentários do ajuste 1" });
    fireEvent.click(button);
    fireEvent.keyDown(await field(), { key: "Escape" });
    await waitFor(() => {
      expect(button).toHaveFocus();
    });
    press("c");
    const shown = await inPanel();
    const name = { name: ptBR["planning.comment.reply"] };
    fireEvent.click(await shown.findByRole("button", name));
    fireEvent.click(shown.getByRole("button", { name: ptBR["planning.comment.cancelReply"] }));
    await waitFor(() => {
      expect(shown.getByRole("button", name)).toHaveFocus();
    });
  });

  it("says why a comment was refused, and keeps the text", async () => {
    refusals["/comments"] = ["too_many_comments"];
    open();
    const shown = await openCell();
    type(await field(), "Mais um");
    fireEvent.keyDown(await field(), { key: "Enter", ctrlKey: true });
    expect(
      await shown.findByText(ptBR["planning.comment.error.too_many_comments"]),
    ).toBeInTheDocument();
    expect(await field()).toHaveValue("Mais um");
    type(await field(), "!"); // what was said is of the text before
    expect(shown.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("keeps what was typed while it is closed, for each cell", async () => {
    open();
    const shown = await openCell();
    type(await field(), "Pela metade");
    fireEvent.click(shown.getByRole("button", { name: ptBR["common.close"] }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    press("End");
    press("c");
    expect(await field()).toHaveValue("");
    press("ArrowLeft");
    press("c");
    await waitFor(async () => {
      expect(await field()).toHaveValue("Pela metade");
    });
  });
});

describe("the marks", () => {
  it("marks the cells that have comments", async () => {
    add();
    add();
    open();
    await goToCell();
    await waitFor(() => {
      expect(cellOfRow(/Bebidas/, 1)).toHaveTextContent("2 comentários");
    });
    expect(cellOfRow(/Bebidas/, 1)?.querySelector("[data-comments]")).not.toBeNull();
    expect(cellOfRow(/Bebidas/, 2)?.querySelector("[data-comments]")).toBeNull();
    expect(bar()).toHaveTextContent("2 comentários");
    press("Home");
    expect(bar()).toHaveTextContent("com comentários em 1 de 2 períodos");
    expect(await axeViolations()).toEqual([]);
  });

  it("asks after the numbers, once for the rows in sight", async () => {
    let release = () => {};
    held = new Promise((done) => {
      release = done;
    });
    open();
    await waitFor(() => {
      expect(asked).toContain("/grid:query");
    });
    expect(asked).not.toContain("/grid:comments");
    release();
    await goToCell();
    await waitFor(() => {
      expect(asked.filter((path) => path === "/grid:comments")).toHaveLength(1);
    });
  });

  it("marks a cell once it is commented on", async () => {
    open();
    await openCell();
    expect(cellOfRow(/Bebidas/, 1)?.querySelector("[data-comments]")).toBeNull();
    type(await field(), "Primeiro");
    fireEvent.keyDown(await field(), { key: "Enter", ctrlKey: true });
    await waitFor(() => {
      expect(cellOfRow(/Bebidas/, 1)).toHaveTextContent("1 comentário");
    });
  });

  it("says when they could not be read, and reads them again", async () => {
    add();
    refusals["/grid:comments"] = ["unexpected"];
    open();
    await goToCell();
    expect(await screen.findByText(ptBR["planning.comment.unread"])).toBeInTheDocument();
    expect(bar()).toHaveTextContent(ptBR["planning.comment.failed"]);
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.retry"] }));
    await waitFor(() => {
      expect(bar()).toHaveTextContent("1 comentário");
    });
    expect(screen.queryByText(ptBR["planning.comment.unread"])).not.toBeInTheDocument();
  });
});

describe("a mention", () => {
  it("names a colleague by the start of their address, by keyboard alone", async () => {
    open();
    const shown = await openCell();
    const text = await field();
    expect(text).toHaveFocus();
    type(text, "Oi @an");
    const list = await shown.findByRole("listbox");
    expect(within(list).getAllByRole("option")).toHaveLength(2);
    expect(asked).toContain("/people an");
    expect(await axeViolations()).toEqual([]);
    fireEvent.keyDown(text, { key: "ArrowDown" });
    const second = within(list).getByRole("option", { name: "andre@acme.com" });
    expect(second).toHaveAttribute("aria-selected", "true");
    expect(text).toHaveAttribute("aria-activedescendant", second.id);
    fireEvent.keyDown(text, { key: "Enter" });
    expect(text).toHaveValue("Oi @andre@acme.com ");
    expect(shown.queryByRole("listbox")).not.toBeInTheDocument();
    type(text, "tudo bem?");
    fireEvent.keyDown(text, { key: "Enter", ctrlKey: true });
    expect(await shown.findByRole("article")).toHaveTextContent("Oi @andre@acme.com tudo bem?");
    expect(sent[0]?.body).toMatchObject({ text: "Oi @[1] tudo bem?", mentions: ["user-3"] });
    expect(text).toHaveFocus();
  });

  it("is not looked for again when the caret comes back to it", async () => {
    open();
    const shown = await openCell();
    const text = await field();
    type(text, "@ana");
    await shown.findByRole("listbox");
    fireEvent.keyDown(text, { key: "Tab" });
    type(text, "oi");
    asked = [];
    text.setSelectionRange("@ana@acme.com".length, "@ana@acme.com".length);
    fireEvent.select(text);
    await act(() => new Promise((done) => setTimeout(done, 400)));
    expect(asked).toEqual([]);
    expect(shown.queryByRole("listbox")).not.toBeInTheDocument();
  });

  it("closes its list with Esc, and then the panel, back to the cell", async () => {
    open();
    const shown = await openCell();
    const text = await field();
    type(text, "@an");
    await shown.findByRole("listbox");
    fireEvent.keyDown(text, { key: "Escape" });
    expect(shown.queryByRole("listbox")).not.toBeInTheDocument();
    fireEvent.keyDown(text, { key: "Escape" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await waitFor(() => {
      expect(grid()).toHaveFocus();
    });
  });

  it("is not made by a place that somebody typed", async () => {
    open();
    const shown = await openCell();
    type(await field(), "Oi @[1]");
    fireEvent.keyDown(await field(), { key: "Enter", ctrlKey: true });
    expect(await shown.findByText(ptBR["planning.comment.wrong.place"])).toBeInTheDocument();
    expect(sent).toEqual([]);
  });
});

describe("the comment of a notice", () => {
  it("opens on what it is on, first and with the focus", async () => {
    const old = add({ text: "A que me avisaram" });
    add({ text: "Uma mais nova" });
    const router = open(`${PAGE}?comment=${old.id}`);
    const shown = await inPanel();
    await shown.findByText("Uma mais nova");
    const said = shown.getAllByRole("article");
    expect(said).toHaveLength(2);
    expect(said[0]).toHaveTextContent("A que me avisaram");
    expect(said[0]).toHaveFocus();
    expect(await panel()).toHaveAccessibleDescription(/BEB; 04\/01\/2027$/);
    fireEvent.click(shown.getByRole("button", { name: ptBR["common.close"] }));
    await waitFor(() => {
      expect(router.state.location.search).toEqual({});
    });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("opens the thread of a reply, also one that is not in its first page", async () => {
    pageSize = 1;
    const thread = add({ cell: null, adjustment_id: edit.id });
    add({ text: "Primeira", reply_to: thread.id });
    const reply = add({ text: "Segunda", reply_to: thread.id });
    open(`${PAGE}?comment=${reply.id}`);
    const shown = await inPanel();
    const said = (await shown.findByText("Segunda")).closest("article");
    await waitFor(() => {
      expect(said).toHaveFocus();
    });
    expect(shown.getByText("Primeira")).toBeInTheDocument();
    // Closed and opened again, it does not take the focus from the button.
    const replies = shown.getByRole("button", { name: "2 respostas" });
    act(() => {
      replies.focus();
    });
    fireEvent.click(replies);
    fireEvent.click(replies);
    await shown.findByText("Segunda");
    expect(replies).toHaveFocus();
    expect(await panel()).toHaveAccessibleDescription(/^Ajuste 1: /);
  });

  it("says that the comment was deleted", async () => {
    open(`${PAGE}?comment=${idOf(99)}`);
    expect(await (await inPanel()).findByText(ptBR["planning.comment.gone"])).toBeInTheDocument();
  });

  it("follows the address to another one, which has the focus", async () => {
    const [one, other] = [add({ text: "Uma" }), add({ text: "Outra" })];
    const router = open(`${PAGE}?comment=${one.id}`);
    await (await inPanel()).findByText("Outra");
    await act(() => router.navigate({ to: ".", search: { comment: other.id } }));
    await act(() => new Promise((done) => setTimeout(done, 20))); // the first panel has gone
    const said = await (await inPanel()).findByText("Outra");
    await waitFor(() => {
      expect(said.closest("article")).toHaveFocus();
    });
  });

  it("gives way to the comments of a cell", async () => {
    const one = add();
    const router = open(`${PAGE}?comment=${one.id}`);
    await inPanel();
    await goToCell();
    press("End");
    press("c");
    await waitFor(async () => {
      expect(await panel()).toHaveAccessibleDescription("Bebidas, 11/01/2027");
    });
    expect(router.state.location.search).toEqual({});
  });
});

describe("deleting a comment", () => {
  const DELETE = ptBR["planning.comment.delete"];
  const EMPTY = ptBR["planning.comment.deleted"];
  const question = () => screen.findByRole("dialog", { name: /^Excluir est/ });
  /** The "Delete" button of what says `text`. */
  const buttonOf = async (text: string) => {
    const item = (await (await inPanel()).findByText(text)).closest("li");
    return within(item as HTMLElement).getAllByRole("button", { name: DELETE })[0] as HTMLElement;
  };
  async function ask(text: string) {
    const button = await buttonOf(text);
    act(() => {
      button.focus();
    });
    fireEvent.click(button);
    return within(await question());
  }
  async function confirm(text: string) {
    fireEvent.click((await ask(text)).getByRole("button", { name: DELETE }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog", { name: /^Excluir est/ })).not.toBeInTheDocument();
    });
  }
  const openReplies = async () => {
    fireEvent.click(await (await inPanel()).findByRole("button", { name: /^\d+ resposta/ }));
  };

  it("is offered to the author and to a tenant admin, and to nobody else", async () => {
    const thread = add({ text: "Da Ana" });
    add({ text: "Resposta minha", reply_to: thread.id, author: eu });
    add({ text: "Resposta do André", reply_to: thread.id, author: andre });
    const offered = async (me: Me) => {
      open(PAGE, me);
      await openCell();
      await openReplies();
      const shown = await inPanel();
      await shown.findByText("Resposta minha");
      const found = shown
        .queryAllByRole("button", { name: DELETE })
        .map((button) => button.closest("li")?.querySelector("article")?.textContent);
      cleanup();
      return found;
    };
    const mine = [expect.stringContaining("Resposta minha")];
    expect(await offered(writer)).toEqual(mine);
    expect(await offered(viewer)).toEqual(mine); // the author, who may not write any more
    expect(await offered(admin)).toHaveLength(3);
  });

  it("asks first, and deletes nothing when cancelled", async () => {
    add({ text: "Engano", author: eu });
    open();
    await openCell();
    const asked = await ask("Engano");
    expect(await question()).toHaveAccessibleDescription(ptBR["planning.comment.delete.forGood"]);
    expect(asked.getByText("Engano")).toBeInTheDocument();
    const cancel = asked.getByRole("button", { name: ptBR["planning.comment.delete.cancel"] });
    expect(cancel).toHaveFocus();
    expect(await axeViolations()).toEqual([]);
    fireEvent.click(cancel);
    await waitFor(async () => {
      expect(await buttonOf("Engano")).toHaveFocus();
    });
    await ask("Engano");
    fireEvent.keyDown(document.activeElement as Element, { key: "Escape" });
    await waitFor(async () => {
      expect(await buttonOf("Engano")).toHaveFocus(); // and the panel is still open
    });
    expect(comments).toHaveLength(1);
  });

  it("keeps the text until the API has answered", async () => {
    add({ text: "Engano", author: eu });
    open();
    await openCell();
    const asked = await ask("Engano");
    let answerNow = () => {};
    const before = provider.api;
    provider.api = async (request) => {
      if (request.method === "DELETE")
        await new Promise<void>((done) => {
          answerNow = done;
        });
      return before(request);
    };
    fireEvent.click(asked.getByRole("button", { name: DELETE }));
    await act(() => new Promise((done) => setTimeout(done, 20)));
    expect(await question()).toBeInTheDocument();
    expect(screen.getAllByText("Engano")).toHaveLength(2); // in the panel and in the question
    answerNow();
    await waitFor(() => {
      expect(screen.queryByText("Engano")).not.toBeInTheDocument();
    });
  });

  it("keeps the place of a comment with replies", async () => {
    const thread = add({ text: "Engano", author: eu });
    add({ text: "Resposta", reply_to: thread.id });
    open();
    const shown = await openCell();
    const asked = await ask("Engano");
    expect(asked.getByText(ptBR["planning.comment.delete.repliesStay"])).toBeInTheDocument();
    fireEvent.click(asked.getByRole("button", { name: DELETE }));
    expect(await shown.findByText(EMPTY)).toBeInTheDocument();
    expect(shown.queryByText("Engano")).not.toBeInTheDocument();
    await openReplies();
    expect(await shown.findByText("Resposta")).toBeInTheDocument();
    expect(
      shown.queryByRole("button", { name: ptBR["planning.comment.reply"] }),
    ).not.toBeInTheDocument();
  });

  it("takes the place away with its last reply", async () => {
    const thread = add({ text: null });
    add({ text: "Uma", reply_to: thread.id, author: eu });
    add({ text: "Outra", reply_to: thread.id, author: eu });
    open();
    const shown = await openCell();
    await openReplies();
    await confirm("Uma");
    expect(shown.getByRole("button", { name: "1 resposta" })).toBeInTheDocument();
    expect(shown.getByText(EMPTY)).toBeInTheDocument();
    await confirm("Outra");
    expect(shown.queryByText(EMPTY)).not.toBeInTheDocument();
    expect(shown.getByText(ptBR["planning.comment.none"])).toBeInTheDocument();
  });

  it("counts the replies written and deleted here", async () => {
    add({ text: "Da Ana" });
    open();
    const shown = await openCell();
    const write = async (text: string) => {
      const reply = shown.queryByRole("button", { name: ptBR["planning.comment.reply"] });
      if (reply !== null) fireEvent.click(reply);
      const into = await field(ptBR["planning.comment.yourReply"]);
      type(into, text);
      fireEvent.keyDown(into, { key: "Enter", ctrlKey: true });
      await shown.findByText(text, { selector: "p" });
    };
    await shown.findByText("Da Ana");
    await write("Uma");
    await write("Outra");
    await confirm("Uma");
    expect(shown.getByRole("button", { name: "1 resposta" })).toBeInTheDocument();
    await confirm("Outra");
    expect(shown.queryByRole("button", { name: /^\d+ resposta/ })).not.toBeInTheDocument();
    await write("Mais uma");
    expect(shown.getByRole("button", { name: "1 resposta" })).toBeInTheDocument();
  });

  it("takes the mark off the cell, without reading the numbers again", async () => {
    add({ text: "Engano", author: eu });
    open();
    await openCell();
    const row = /Bebidas/;
    await waitFor(() => {
      expect(cellOfRow(row, 1)).toHaveTextContent("1 comentário");
    });
    const reads = () => asked.filter((path) => path === "/grid:query").length;
    await act(() => new Promise((done) => setTimeout(done, 300))); // the grid is all read
    const before = reads();
    await confirm("Engano");
    await waitFor(() => {
      expect(cellOfRow(row, 1)).not.toHaveTextContent("comentário");
    });
    expect(reads()).toBe(before);
  });

  describe("gives the focus to what is left", () => {
    const articleOf = async (text: string) =>
      (await (await inPanel()).findByText(text)).closest("article");
    const lands = async (on: () => Promise<Element | null>) => {
      await waitFor(async () => {
        expect(await on()).toHaveFocus();
      });
      expect((await inPanel()).getByText(ptBR["planning.comment.delete.done"])).toHaveAttribute(
        "role",
        "status",
      );
    };

    it("the place that stays", async () => {
      const thread = add({ text: "Engano", author: eu });
      add({ reply_to: thread.id });
      open();
      await openCell();
      await confirm("Engano");
      await lands(() => articleOf(EMPTY));
    });

    it("the next comment, and then the one before", async () => {
      for (const text of ["Antiga", "Do meio", "Nova"]) add({ text, author: eu });
      open();
      await openCell(); // the newest first
      await confirm("Do meio");
      await lands(() => articleOf("Antiga"));
      await confirm("Antiga");
      await lands(() => articleOf("Nova"));
    });

    it("the next reply, the one before, and then the thread", async () => {
      const thread = add({ text: "Da Ana" });
      for (const text of ["Uma", "Duas", "Três"]) add({ text, author: eu, reply_to: thread.id });
      open();
      await openCell();
      await openReplies();
      await confirm("Duas");
      await lands(() => articleOf("Três"));
      await confirm("Três");
      await lands(() => articleOf("Uma"));
      await confirm("Uma");
      await lands(() => articleOf("Da Ana"));
    });

    it("the comment beside a thread that went with its last reply", async () => {
      add({ text: "Outro comentário" });
      const thread = add({ text: null });
      add({ text: "Resposta", author: eu, reply_to: thread.id });
      open();
      await openCell();
      await openReplies();
      await confirm("Resposta");
      await lands(() => articleOf("Outro comentário"));
    });

    it("the text field, or the button that closes for who cannot write", async () => {
      add({ text: "Engano", author: eu });
      open();
      await openCell();
      await confirm("Engano");
      await lands(() => field());
      cleanup();
      add({ text: "Engano", author: eu });
      open(PAGE, viewer);
      await openCell();
      await confirm("Engano");
      await lands(async () =>
        (await inPanel()).getByRole("button", { name: ptBR["common.close"] }),
      );
    });
  });

  it("says that somebody deleted it first", async () => {
    const one = add({ text: "Engano", author: eu });
    open();
    const shown = await openCell();
    const asked = await ask("Engano");
    remove(one);
    fireEvent.click(asked.getByRole("button", { name: DELETE }));
    expect(await shown.findByText(ptBR["planning.comment.delete.already"])).toBeInTheDocument();
    expect(screen.queryByText("Engano")).not.toBeInTheDocument();
  });

  it("says that it is not allowed", async () => {
    const one = add({ text: "Engano", author: eu });
    refusals[`/comments/${one.id}`] = ["forbidden"];
    open();
    await openCell();
    const asked = await ask("Engano");
    fireEvent.click(asked.getByRole("button", { name: DELETE }));
    expect(await asked.findByRole("alert")).toHaveTextContent(
      ptBR["planning.comment.delete.forbidden"],
    );
    fireEvent.click(asked.getByRole("button", { name: ptBR["planning.comment.delete.cancel"] }));
    await waitFor(async () => {
      expect(await buttonOf("Engano")).toHaveFocus();
    });
  });

  it.each([DELETE, ptBR["planning.comment.delete.cancel"]])(
    "deletes once when the answer was lost, then: %s",
    async (then) => {
      const one = add({ text: "Engano", author: eu });
      refusals[`/comments/${one.id}`] = ["lost"];
      open();
      const shown = await openCell();
      const asked = await ask("Engano");
      fireEvent.click(asked.getByRole("button", { name: DELETE }));
      expect(await asked.findByRole("alert")).toHaveTextContent(
        ptBR["planning.comment.delete.unknown"],
      );
      fireEvent.click(asked.getByRole("button", { name: then }));
      expect(await shown.findByText(ptBR["planning.comment.delete.done"])).toBeInTheDocument();
      expect(screen.queryByText("Engano")).not.toBeInTheDocument();
      expect(screen.queryByText(ptBR["planning.comment.delete.already"])).not.toBeInTheDocument();
      await waitFor(async () => {
        expect(await field()).toHaveFocus();
      });
    },
  );

  it("remembers a lost answer when nobody could say, on closing, what is left", async () => {
    const one = add({ text: "Engano", author: eu });
    refusals[`/comments/${one.id}`] = ["lost", "rate_limited"];
    open();
    const shown = await openCell();
    const first = await ask("Engano");
    fireEvent.click(first.getByRole("button", { name: DELETE }));
    await first.findByRole("alert");
    fireEvent.click(first.getByRole("button", { name: ptBR["planning.comment.delete.cancel"] }));
    await waitFor(async () => {
      expect(await buttonOf("Engano")).toHaveFocus();
    });
    await confirm("Engano");
    expect(shown.getByText(ptBR["planning.comment.delete.done"])).toBeInTheDocument();
    expect(screen.queryByText(ptBR["planning.comment.delete.already"])).not.toBeInTheDocument();
  });

  it("counts what is left in the list", async () => {
    add({ text: "Da Ana" });
    add({ text: "Engano", author: eu });
    open();
    const shown = await openCell();
    expect(await shown.findByText("Mostrando 2")).toBeInTheDocument();
    await confirm("Engano");
    expect(shown.getByText("Mostrando 1")).toBeInTheDocument();
  });

  it("reads the list again when it cannot read what is left", async () => {
    const one = add({ text: "Engano", author: eu });
    add({ text: "Resposta", reply_to: one.id });
    open(`${PAGE}?comment=${one.id}`);
    const shown = await inPanel();
    const asked = await ask("Engano");
    const before = provider.api;
    provider.api = (request) => {
      if (request.method === "GET" && request.url.endsWith(one.id))
        return Promise.resolve(Response.json({ code: "internal_error" }, { status: 500 }));
      return before(request);
    };
    fireEvent.click(asked.getByRole("button", { name: DELETE }));
    expect(await shown.findByText(EMPTY)).toBeInTheDocument();
    expect(screen.queryByText("Engano")).not.toBeInTheDocument();
    await waitFor(async () => {
      expect(await field()).toHaveFocus();
    });
  });
});
