/** The ranges under the numbers of a plan's grid: when they are asked for, what they say, and beside edits. */
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { Session } from "../../auth/session";
import { LOCALE_STORAGE_KEY } from "../../i18n/locales";
import { openApp } from "../../test/app";
import { axeViolations } from "../../test/axe";
import { ptBR } from "../../test/intl";
import { apiFor, meFixture } from "../../test/me";
import { fakeProvider, type FakeProvider } from "../../test/provider";
import type { Edit } from "./edits";
import { answer, planApi, PLAN_ID, rangesOf, STATUS, type GridQuery } from "./fixtures";

const PAGE = `/plans/${PLAN_ID}`;
const ON = `${PAGE}?ranges=true`;
const ROOT = `/api/v1/plan-versions/${PLAN_ID}`;
const OPEN = `open=${encodeURIComponent('[["BEB"]]')}`;
const planner = meFixture({ permissions: ["data.read", "consensus.edit"] });

type Ranges = ReturnType<typeof rangesOf>;

let provider: FakeProvider;
let session: Session;
/** What was asked for, in order: "numbers" or "ranges", and inside which row. */
let asked: string[];
let rangeQueries: GridQuery[];
let refusals: string[]; // the codes of the next answers with ranges
let pageSize: number;
let series: number; // of every row
let changed: (ranges: Ranges) => Ranges;
/** What the numbers, and the ranges, inside a row wait for. */
let numbersWait: (query: GridQuery) => Promise<void> | undefined;
let rangesWait: (query: GridQuery) => Promise<void> | undefined;
/** The only edit: the first number of "Bebidas" becomes 9.000 once it is applied. */
let edit: Edit | undefined;

const EDIT: Edit = {
  id: "01a2a8bc-0000-7000-8000-000000000101",
  seq: 1,
  base_seq: 0,
  operation: "set_total",
  value: 9000,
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
};
const APPLIED: Edit = { ...EDIT, status: "applied", series: 12, delta: 7499.6 };

function numbers(query: GridQuery) {
  const found = answer(query, pageSize);
  const isApplied = edit?.status === "applied";
  const rows = found.rows.map((row) =>
    isApplied && row.code === "BEB" ? { ...row, consensus: [9000, ...row.values.slice(1)] } : row,
  );
  return {
    ...found,
    rows: rows.map((row) => ({ ...row, series })),
    seq: isApplied ? 1 : 0,
    pending: edit?.status === "pending",
  };
}

async function api(request: Request): Promise<Response> {
  const { pathname } = new URL(request.url);
  if (pathname === `${ROOT}/adjustments`)
    return Response.json({ items: edit === undefined ? [] : [edit], next_cursor: null });
  if (pathname !== `${ROOT}/grid:query` && pathname !== `${ROOT}/grid:ranges`)
    return planApi(pathname) ?? apiFor(planner)(request);
  const query = (await request.clone().json()) as GridQuery;
  const inside = [...query.parents, ...(query.cursor === undefined ? [] : [query.cursor])];
  const isRanges = pathname.endsWith(":ranges");
  asked.push([isRanges ? "ranges" : "numbers", ...inside].join(" "));
  if (!isRanges) {
    await numbersWait(query);
    return Response.json(numbers(query));
  }
  rangeQueries.push(query);
  const code = refusals.shift();
  await rangesWait(query);
  return code === undefined
    ? Response.json(changed(rangesOf(query, pageSize)))
    : Response.json({ code }, { status: STATUS[code] ?? 409 });
}

const open = (path = PAGE) => openApp(path, session);
const row = (name: RegExp) => screen.findByRole("row", { name });
const box = () => screen.findByRole("checkbox", { name: ptBR["planning.ranges.show"] });
const rangesAsked = () => asked.filter((one) => one.startsWith("ranges"));
const numbersAsked = () => asked.filter((one) => one.startsWith("numbers"));
/** The cells of the periods, as a screen reader says them. */
const heard = (name: RegExp) =>
  within(screen.getByRole("row", { name }))
    .getAllByRole("gridcell")
    .slice(1)
    .map((cell) => {
      const copy = cell.cloneNode(true) as Element;
      copy.querySelectorAll('[aria-hidden="true"]').forEach((one) => {
        one.remove();
      });
      return copy.textContent;
    });
/** Every request that could be made, was. */
const settled = () => act(() => new Promise((resolve) => setTimeout(resolve, 50)));

function gate() {
  let release = () => {};
  const wait = new Promise<void>((resolve) => {
    release = resolve;
  });
  return { wait, release };
}

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  provider = fakeProvider();
  provider.api = api;
  session = new Session();
  asked = [];
  rangeQueries = [];
  refusals = [];
  pageSize = 200;
  series = 12;
  changed = (ranges) => ranges;
  numbersWait = () => undefined;
  rangesWait = () => undefined;
  edit = undefined;
  // jsdom has no layout: without a size, nothing is on screen.
  vi.spyOn(Element.prototype, "clientHeight", "get").mockReturnValue(600);
  vi.spyOn(Element.prototype, "clientWidth", "get").mockReturnValue(1200);
});

afterEach(() => {
  vi.useRealTimers();
  cleanup();
  session.close();
  localStorage.clear();
  vi.restoreAllMocks();
});

describe("the switch of the ranges", () => {
  it("shows the ranges under the numbers, after them", async () => {
    const { wait, release } = gate();
    rangesWait = () => wait;
    open();
    const first = await row(/Bebidas/);
    fireEvent.click(await box());
    expect(await within(first).findAllByText("…")).toHaveLength(2);
    expect(within(first).getAllByText("1.500")).not.toEqual([]); // the numbers do not wait
    expect(heard(/Bebidas/)).toEqual(["1.500", "0,05"]);
    release();
    expect(await within(first).findByText("1.350 – 1.650")).toBeInTheDocument();
    expect(within(first).getByText("0,045 – 0,055")).toBeInTheDocument();
    expect(heard(/Bebidas/)).toEqual(["1.500, de 1.350 a 1.650", "0,05, de 0,045 a 0,055"]);
    expect(rangeQueries).toEqual([
      expect.objectContaining({ parents: [], limit: 200, rows: expect.any(Array) as unknown }),
    ]);
    expect(await axeViolations()).toEqual([]);
  });

  it("asks for no range while they are off, nor again when they come back", async () => {
    open();
    await row(/Bebidas/);
    await settled();
    expect(await box()).not.toBeChecked();
    expect(rangesAsked()).toEqual([]);
    fireEvent.click(await box());
    await screen.findByText("1.350 – 1.650");
    fireEvent.click(await box());
    await waitFor(() => {
      expect(screen.queryByText("1.350 – 1.650")).not.toBeInTheDocument();
    });
    fireEvent.click(await box());
    expect(await screen.findByText("1.350 – 1.650")).toBeInTheDocument();
    await settled();
    expect(asked).toEqual(["numbers", "ranges"]);
  });

  it("keeps an answer that comes while they are off", async () => {
    const { wait, release } = gate();
    rangesWait = () => wait;
    open(ON);
    await row(/Bebidas/);
    await waitFor(() => {
      expect(rangesAsked()).toHaveLength(1);
    });
    fireEvent.click(await box());
    await waitFor(() => {
      expect(screen.queryByText("…")).not.toBeInTheDocument();
    });
    release();
    await settled();
    fireEvent.click(await box());
    expect(await screen.findByText("1.350 – 1.650")).toBeInTheDocument();
    expect(rangesAsked()).toHaveLength(1);
  });

  it("never shows the ranges of another view, however late they come", async () => {
    const { wait, release } = gate();
    rangesWait = ({ first }) => (first === null || first === undefined ? wait : undefined);
    changed = (ranges) => {
      const { first } = rangeQueries.at(-1) ?? {};
      const later = first !== null && first !== undefined;
      const rows = ranges.rows.map((one) => (later ? { ...one, low: [1200, 0.04] } : one));
      return { ...ranges, rows };
    };
    const router = open(ON);
    await row(/Bebidas/);
    await waitFor(() => {
      expect(rangesAsked()).toHaveLength(1);
    });
    const search = { ranges: true as const, first: "2027-01-04" };
    await act(() => router.navigate({ to: ".", search }));
    expect(await screen.findByText("1.200 – 1.650")).toBeInTheDocument();
    expect(rangeQueries.map(({ first }) => first)).toEqual([undefined, "2027-01-04"]);
    changed = (ranges) => ranges;
    release();
    await settled();
    expect(screen.getByText("1.200 – 1.650")).toBeInTheDocument();
    expect(screen.queryByText("1.350 – 1.650")).not.toBeInTheDocument();
  });

  it("asks for the ranges of each open row and page, when no numbers are waiting", async () => {
    pageSize = 2;
    const { wait, release } = gate();
    numbersWait = ({ parents }) => (parents.length > 0 ? wait : undefined);
    open(`${ON}&${OPEN}`);
    await row(/Bebidas/);
    await settled();
    expect(rangesAsked()).toEqual([]); // the numbers inside "Bebidas" are on their way
    release();
    await row(/Refrigerantes/);
    await waitFor(() => {
      expect(rangesAsked()).toEqual(["ranges", "ranges BEB"]);
    });
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.more"] }));
    await waitFor(() => {
      expect(rangesAsked()).toEqual(["ranges", "ranges BEB", "ranges 2"]);
    });
    expect(asked.indexOf("numbers 2")).toBeLessThan(asked.indexOf("ranges 2"));
  });

  it("asks for two pages at a time", async () => {
    const paths = [["BEB"], ["LIM"], [null]];
    let running = 0;
    let most = 0;
    rangesWait = async () => {
      running += 1;
      most = Math.max(most, running);
      await new Promise((resolve) => setTimeout(resolve, 5));
      running -= 1;
    };
    open(`${ON}&open=${encodeURIComponent(JSON.stringify(paths))}`);
    await waitFor(() => {
      expect(rangesAsked()).toHaveLength(4);
    });
    expect(most).toBe(2);
  });

  it("keeps the switch in the address and works by keyboard", async () => {
    const router = open();
    const found = await box();
    const steps = router.history.length;
    expect(found.tagName).toBe("INPUT"); // the browser's own: Tab reaches it and Space changes it
    expect(found).not.toHaveAttribute("tabindex");
    fireEvent.click(found);
    await waitFor(() => {
      expect(router.state.location.search).toEqual({ ranges: true });
    });
    await screen.findByText("1.350 – 1.650");
    const grid = screen.getByRole("treegrid");
    fireEvent.keyDown(grid, { key: "End" });
    fireEvent.keyDown(grid, { key: "ArrowLeft" });
    const current = document.getElementById(grid.getAttribute("aria-activedescendant") ?? "none");
    expect(current).toHaveTextContent("1.500, de 1.350 a 1.650");
    fireEvent.click(await box());
    await waitFor(() => {
      expect(router.state.location.search).toEqual({});
    });
    expect(router.history.length).toBe(steps); // not a step to go back to
  });

  it("keeps the same rows and weeks in sight as the cells grow and shrink", async () => {
    open(`${PAGE}?rows=channel.1`);
    await row(/^W-1 /);
    const grid = screen.getByRole("treegrid");
    const place = { top: 0, left: 0 };
    // A browser cuts the scroll to the end of a table that shrank, before the page can read it.
    const end = () => Number.parseFloat(within(grid).getByRole("rowgroup").style.height) - 600;
    Object.defineProperties(grid, {
      scrollTop: {
        get: () => (place.top = Math.min(place.top, end())),
        set: (top: number) => (place.top = Math.min(top, end())),
      },
      scrollLeft: { get: () => place.left, set: (left: number) => (place.left = left) },
    });
    const end36 = 201 * 36 - 600;
    grid.scrollTop = end36;
    grid.scrollLeft = 112;
    fireEvent.scroll(grid);
    fireEvent.click(await box());
    await waitFor(() => {
      expect(grid.scrollTop).toBeCloseTo((end36 * 52) / 36);
    });
    expect(grid.scrollLeft).toBeCloseTo(208);
    fireEvent.scroll(grid);
    fireEvent.click(await box());
    await waitFor(() => {
      expect(grid.scrollTop).toBeCloseTo(end36);
    });
    expect(grid.scrollLeft).toBeCloseTo(112);
  });

  it("opens with the ranges of its address", async () => {
    open(ON);
    expect(await screen.findByText("1.350 – 1.650")).toBeInTheDocument();
    expect(await box()).toBeChecked();
  });
});

describe("what the ranges do not cover", () => {
  it.each(["month", "quarter"])(
    "says that only weeks have ranges, without asking: %s",
    async (bucket) => {
      open(`${ON}&bucket=${bucket}`);
      expect(await within(await row(/Bebidas/)).findByText("3.001")).toBeInTheDocument();
      expect(screen.getByText(ptBR["planning.ranges.weeks_only"])).toBeInTheDocument();
      await settled();
      expect(rangesAsked()).toEqual([]);
      expect(screen.queryByText("…")).not.toBeInTheDocument();
    },
  );

  it("says that the plan's forecast has none, and asks once", async () => {
    changed = (ranges) => ({ ...ranges, unavailable: "run_without_errors", rows: [], periods: [] });
    open(`${ON}&${OPEN}`);
    expect(await screen.findByText(ptBR["planning.ranges.run_without_errors"])).toBeInTheDocument();
    expect(await row(/Refrigerantes/)).toBeInTheDocument();
    await settled();
    expect(rangesAsked()).toEqual(["ranges"]);
    expect(within(await row(/Bebidas/)).getByText("1.500")).toBeInTheDocument();
    expect(screen.queryByText("…")).not.toBeInTheDocument();
  });

  it("tells apart what was not tested or measured", async () => {
    changed = (ranges) => ({
      ...ranges,
      measured_periods: 1,
      rows: ranges.rows.map((one) =>
        one.code === "BEB"
          ? { ...one, measured_series: 4 }
          : one.code === "LIM"
            ? { ...one, measured_series: 0, low: null, high: null }
            : one,
      ),
    });
    open(ON);
    const first = await row(/Bebidas/);
    expect(await within(first).findByText("4 de 12 medidas")).toBeInTheDocument();
    expect(within(first).getByText("0,045 – 0,055")).toBeInTheDocument(); // not tested, and shown
    const none = await row(/Limpeza/);
    expect(within(none).getByText("0 de 12 medidas")).toBeInTheDocument();
    expect(within(none).getAllByText(ptBR["planning.ranges.none"])).toHaveLength(2);
    expect(heard(/Limpeza/)).toEqual(["1.501, sem faixa", "0,05, sem faixa"]);
    const outside = await row(new RegExp(ptBR["planning.outside"]));
    expect(within(outside).queryByText(/medidas/)).not.toBeInTheDocument();
    const untested = ptBR["planning.ranges.untestedColumn"];
    expect(screen.getAllByRole("columnheader").map((one) => one.textContent)).toEqual([
      ptBR["planning.column.name"],
      ptBR["planning.column.series"],
      "04/01/2027",
      `11/01/2027${untested}`,
    ]);
    expect(screen.getByText(ptBR["planning.ranges.untested"])).toBeInTheDocument();
    // The largest groups, which nothing can check, are in the words beside the switch.
    expect(screen.getByText(ptBR["planning.ranges.about"])).toHaveTextContent("a empresa toda");
    expect(await axeViolations()).toEqual([]);
  });

  it("does not say that a row of one series was not measured", async () => {
    changed = (ranges) => ({
      ...ranges,
      rows: ranges.rows.map((one) => ({ ...one, series: 1, measured_series: 0 })),
    });
    series = 1;
    open(ON);
    await screen.findByText("1.350 – 1.650");
    expect(screen.queryByText(/medidas/)).not.toBeInTheDocument();
  });
});

describe("when the ranges do not come", () => {
  it("keeps the numbers when the ranges fail, and asks again on request", async () => {
    refusals = ["internal_error"];
    open(ON);
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["planning.ranges.failed"]);
    expect(heard(/Bebidas/)).toEqual(["1.500", "0,05"]);
    expect(screen.queryByText("…")).not.toBeInTheDocument(); // nothing is on its way
    await settled();
    expect(rangesAsked()).toHaveLength(1);
    expect(await axeViolations()).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.retry"] }));
    expect(await screen.findByText("1.350 – 1.650")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(numbersAsked()).toHaveLength(1);
  });

  it("waits for the ranges when the rate limit is reached", async () => {
    refusals = ["rate_limited"];
    open();
    await row(/Bebidas/);
    const found = await box();
    vi.useFakeTimers();
    fireEvent.click(found);
    await act(() => vi.advanceTimersByTimeAsync(4000));
    expect(rangesAsked()).toHaveLength(1);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    await act(() => vi.advanceTimersByTimeAsync(1500));
    expect(screen.getByText("1.350 – 1.650")).toBeInTheDocument();
    expect(rangesAsked()).toHaveLength(2);
  });
});

describe("beside edits", () => {
  it("says that the range under an edited number is the forecast's", async () => {
    edit = APPLIED;
    open(ON);
    const first = await row(/Bebidas/);
    expect(await within(first).findByText("previsão 1.350 – 1.650")).toBeInTheDocument();
    expect(within(first).getByText("0,045 – 0,055")).toBeInTheDocument(); // not edited
    expect(heard(/Bebidas/)).toEqual([
      "9.000, ajustado. A previsão é 1.500, de 1.350 a 1.650",
      "0,05, de 0,045 a 0,055",
    ]);
    expect(await axeViolations()).toEqual([]);
  });

  it("changes an edited cell without asking for the ranges again", async () => {
    edit = EDIT;
    open(ON);
    await screen.findByText("1.350 – 1.650");
    expect(heard(/Bebidas/)[0]).toBe("1.500, de 1.350 a 1.650"); // not applied: nothing looks saved
    edit = APPLIED;
    expect(
      await screen.findByText("previsão 1.350 – 1.650", {}, { timeout: 4000 }),
    ).toBeInTheDocument();
    expect(heard(/Bebidas/)[0]).toMatch(/^9\.000, ajustado/);
    await settled();
    expect(rangesAsked()).toHaveLength(1);
    expect(numbersAsked()).toHaveLength(2);
  });

  it("keeps the range in sight while a number is typed", async () => {
    open(ON);
    const line = await screen.findByText("1.350 – 1.650");
    fireEvent.click(line);
    fireEvent.doubleClick(line);
    const field = await screen.findByRole("textbox");
    expect(field).toHaveFocus();
    expect(line).toBeInTheDocument();
    expect(field).toHaveAccessibleDescription("1.500, de 1.350 a 1.650");
    fireEvent.change(field, { target: { value: "1.5" } });
    fireEvent.keyDown(field, { key: "Enter" });
    expect(field).toBeInvalid();
    expect(field).toHaveAccessibleDescription(/1\.234,5.*1\.500, de 1\.350 a 1\.650$/);
    expect(await axeViolations()).toEqual([]);
    fireEvent.keyDown(field, { key: "Escape" });
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    expect(screen.getByRole("treegrid")).toHaveFocus();
  });
});
