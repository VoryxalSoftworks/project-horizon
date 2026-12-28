/** What the edits of a frozen plan added, inside the app, against an API that answers as `planning/http/fva.py` does. */
import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Me } from "../../auth/me";
import { Session } from "../../auth/session";
import { catalogues, LOCALE_STORAGE_KEY, LOCALES, type Locale } from "../../i18n/locales";
import { openApp } from "../../test/app";
import { axeViolations } from "../../test/axe";
import { apiFor, meFixture } from "../../test/me";
import { fakeProvider, type FakeProvider } from "../../test/provider";
import type { Plan } from "./api";
import { answer, plan, planApi, PLAN_ID, uncompared, type GridQuery } from "./fixtures";
import { coverageOf, directionOf, thinness, type Adjuster, type ValueAdded } from "./valueAdded";

const PAGE = `/plans/${PLAN_ID}`;
const ROOT = `/api/v1/plan-versions/${PLAN_ID}`;
const viewer = meFixture();
const approver = meFixture({ permissions: ["data.read", "plans.publish"] });
const frozen: Plan = {
  ...plan,
  status: "frozen",
  published_at: "2027-01-01T12:00:00Z",
  published_by: "bruno",
  freezes_at: "2027-01-04T03:00:00Z",
  frozen_at: "2027-01-04T03:00:20Z",
  frozen_by: "scheduler",
};

const SOLD = 150;
const share = (units: number, sold = SOLD) => ({
  units,
  percent: sold > 0 ? (100 * units) / sold : null,
});
/** All of it in the first of two periods. */
const error = (units: number, sold = SOLD) => ({
  ...share(units, sold),
  by_period: [share(units, sold), share(0, sold)],
});
const adjuster = (user_id: string | null, units: number, email?: string | null): Adjuster => ({
  person:
    user_id === null
      ? null
      : { user_id, email: email === undefined ? `${user_id}@acme.test` : email },
  added: error(units),
});
/** The worked example of 05-planning-engine §6, by SKU. */
const measured: ValueAdded = {
  ...uncompared,
  measured_at: "2027-01-20T12:00:00Z",
  snapshot_version: 4,
  periods: ["2027-01-04", "2027-01-11"],
  sold: [SOLD, 0],
  compared: [800, 800],
  missing: [150, 100],
  censored: [50, 100],
  forecast_error: error(40),
  plan_error: error(20),
  added: error(20),
  adjusters: [adjuster(null, 20)],
};

let provider: FakeProvider;
let session: Session;
let made: Plan;
/** What the API says of a level, "product.3", or of each series on its own, "". */
let results: (level: string) => ValueAdded | Response;
let asked: string[];

async function api(request: Request, me: Me): Promise<Response> {
  const { pathname, searchParams } = new URL(request.url);
  if (pathname === `${ROOT}/fva`) {
    asked.push(searchParams.toString());
    const hierarchy = searchParams.get("hierarchy");
    const found = results(
      hierarchy === null ? "" : `${hierarchy}.${searchParams.get("level") ?? ""}`,
    );
    return found instanceof Response ? found : Response.json(found);
  }
  if (pathname === `${ROOT}/grid:query`)
    return Response.json(answer((await request.json()) as GridQuery));
  if (pathname === `${ROOT}:freeze`) made = frozen;
  if (pathname === ROOT || pathname === `${ROOT}:freeze`)
    return Response.json(made, { headers: { ETag: '"1"' } });
  return planApi(pathname, made) ?? apiFor(me)(request);
}

let words = catalogues.en;
function open(me: Me = viewer, path = PAGE) {
  provider.api = (request) => api(request, me);
  return openApp(path, session);
}
const card = () => screen.findByRole("region", { name: words["planning.value.title"] });
const says = async (text: string | RegExp) => {
  await waitFor(async () => {
    expect(await card()).toHaveTextContent(text);
  });
  return card();
};
const people = async () => {
  const table = await screen.findByRole("table", { name: words["planning.value.byWhom"] });
  return within(table)
    .getAllByRole("row")
    .slice(1)
    .map((row) => row.textContent);
};
const level = () => screen.findByRole("combobox", { name: words["planning.value.level"] });

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "en");
  words = catalogues.en;
  provider = fakeProvider();
  session = new Session();
  made = frozen;
  results = () => measured;
  asked = [];
  // jsdom has no layout: without a size, the grid has no cells.
  vi.spyOn(Element.prototype, "clientHeight", "get").mockReturnValue(600);
  vi.spyOn(Element.prototype, "clientWidth", "get").mockReturnValue(1200);
});

afterEach(() => {
  vi.restoreAllMocks();
  cleanup();
  session.close();
  localStorage.clear();
});

describe("the errors of a frozen plan", () => {
  it("shows the errors and what the edits added", async () => {
    open();
    const found = await says(words["planning.value.headline.closer"]);
    const figures = within(found)
      .getAllByRole("definition")
      .map((one) => one.textContent);
    expect(figures).toEqual(["26.7%", "13.3%", "+13.3 pp closer"]);
    expect(asked).toEqual([""]);
  });

  it("asks for the level that is chosen, and keeps the focus there", async () => {
    results = (of) =>
      of === "product.3"
        ? { ...measured, forecast_error: error(0), plan_error: error(30), added: error(-30) }
        : measured;
    open();
    const field = await level();
    const status = within(await card()).getByRole("status");
    expect(within(field).getAllByRole("option")[0]).toHaveTextContent("Each series on its own");
    field.focus();
    fireEvent.change(field, { target: { value: "product.3" } });
    await says(words["planning.value.headline.further"]);
    expect(asked).toEqual(["", "hierarchy=product&level=3"]);
    expect(await level()).toBe(field);
    expect(within(await card()).getByRole("status")).toBe(status); // so that the change is heard
    expect(field).toHaveFocus();
  });

  it("asks for the demand that the grid shows", async () => {
    made = { ...frozen, demand_types: ["order", "invoice"] };
    results = () => ({ ...measured, demand_type: "invoice" });
    open(viewer, `${PAGE}?type=invoice`);
    await says("Demand: Invoice.");
    expect(asked).toEqual(["demand_type=invoice"]);
  });

  it("waits for the grid to say which kinds of demand there are, and asks again", async () => {
    made = { ...frozen, demand_types: null };
    results = () => Response.json({ code: "demand_type_required" }, { status: 422 });
    let release = () => {};
    const held = new Promise<void>((done) => {
      release = done;
    });
    provider.api = async (request) => {
      if (new URL(request.url).pathname === `${ROOT}/grid:query`) await held;
      return api(request, viewer);
    };
    openApp(PAGE, session);
    await waitFor(() => {
      expect(asked).toEqual([""]);
    });
    await new Promise((done) => setTimeout(done, 50)); // the refusal is there
    expect(await says(words["common.loading"])).not.toHaveTextContent(
      words["planning.value.unread"],
    );
    made = { ...frozen, demand_types: ["order", "invoice"] };
    results = () => uncompared;
    release();
    await says(words["planning.value.afterwards"]);
    expect(asked.at(-1)).toBe("demand_type=order");
  });

  it("does not wait for kinds of demand that cannot be read", async () => {
    made = { ...frozen, demand_types: null }; // also once the grid was read
    provider.api = (request) =>
      new URL(request.url).pathname === `${ROOT}/grid:query`
        ? Response.json({ code: "demand_type_required" }, { status: 422 })
        : api(request, viewer);
    results = () => Response.json({ code: "demand_type_required" }, { status: 422 });
    openApp(PAGE, session);
    const found = await says(words["planning.value.unread"]);
    expect(within(found).getByRole("button", { name: words["common.retry"] })).toBeVisible();
    expect(found).not.toHaveTextContent(words["common.loading"]);
  });

  it("says a gain and a loss in words and with a sign", async () => {
    results = () => ({
      ...measured,
      adjusters: [adjuster("ana", -10), adjuster("bia", 30), adjuster("cid", 0.01)],
    });
    open(approver);
    expect(await people()).toEqual([
      "ana@acme.test-6.7 pp further-10",
      "bia@acme.test+20 pp closer+30",
      "cid@acme.test0 pp about the same0",
    ]);
  });

  it("shows units where nothing was sold", async () => {
    results = () => ({
      ...measured,
      sold: [0, 0],
      forecast_error: error(1200, 0),
      plan_error: error(1260.4, 0),
      added: error(-60.4, 0),
    });
    open();
    const found = await says(words["planning.value.noPercent"]);
    expect(
      within(found)
        .getAllByRole("definition")
        .map((one) => one.textContent),
    ).toEqual(["1,200 units", "1,260 units", "-60.4 units further"]);
  });

  it("shows each period, and nothing where none was compared", async () => {
    results = () => ({ ...measured, compared: [800, 0], missing: [150, 900] });
    open();
    fireEvent.click(await screen.findByText(words["planning.value.byPeriod"]));
    const rows = within(await card())
      .getAllByRole("row")
      .slice(-2)
      .map((row) => within(row).getAllByRole("cell"))
      .map((cells) => cells.map((cell) => cell.textContent));
    expect(rows).toEqual([
      ["150", "26.7%", "13.3%", "+13.3 pp", "800", "150", "50"],
      ["–", "–", "–", "–", "0", "900", "100"],
    ]);
  });

  it.each(["draft", "in_review", "superseded"])("has no card on a plan that is %s", async (one) => {
    made = { ...frozen, status: one };
    open(approver);
    await screen.findByRole("treegrid");
    expect(screen.queryByText(words["planning.value.title"])).not.toBeInTheDocument();
    expect(asked).toEqual([]);
  });

  it("shows the card once the plan freezes", async () => {
    made = { ...frozen, status: "published", frozen_at: null, frozen_by: null };
    open(approver);
    await says("This plan freezes by itself on 01/04/2027");
    expect(asked).toEqual([]);
    fireEvent.click(await screen.findByRole("button", { name: words["planning.move.freeze"] }));
    fireEvent.click(await screen.findByRole("button", { name: words["planning.confirm.freeze"] }));
    await says(words["planning.value.headline.closer"]);
  });
});

describe("who edited", () => {
  it("shows each adjuster to who may publish, by address and not by result", async () => {
    results = () => ({
      ...measured,
      adjusters: [
        adjuster("gone", 50, null),
        adjuster("cid", 40),
        adjuster("bia", -5),
        adjuster("user-1", 1),
      ],
    });
    open(approver);
    await people();
    const names = screen
      .getAllByRole("rowheader")
      .slice(0, 4)
      .map((one) => one.textContent);
    expect(names).toEqual([
      "user-1@acme.test (you)",
      "bia@acme.test",
      "cid@acme.test",
      words["planning.review.noAddress"],
    ]);
    expect(await card()).not.toHaveTextContent(words["planning.value.whoSees"]);
    expect(await card()).toHaveTextContent(words["planning.value.noJudgement"]);
  });

  it("shows the own part and the others' edits added together", async () => {
    results = () => ({ ...measured, adjusters: [adjuster(null, 30), adjuster("user-1", -10)] });
    open();
    expect(await people()).toEqual([
      "user-1@acme.test (you)-6.7 pp further-10",
      "Edits of the others, added together+20 pp closer+30",
    ]);
    expect(await card()).toHaveTextContent(words["planning.value.whoSees"]);
  });

  it("shows ten people, and the others on request", async () => {
    const all = Array.from({ length: 12 }, (_, n) => adjuster(`p${String(n + 10)}`, n));
    results = () => ({ ...measured, adjusters: all });
    open(approver);
    expect(await people()).toHaveLength(10);
    fireEvent.click(screen.getByRole("button", { name: "Show all 12 people" }));
    expect(await people()).toHaveLength(12);
    expect(screen.getByRole("rowheader", { name: "p20@acme.test" })).toHaveFocus();
  });

  it("says that a plan has no edits", async () => {
    results = () => ({ ...measured, plan_error: error(40), added: error(0), adjusters: [] });
    open();
    await says(words["planning.value.headline.none"]);
    expect(screen.queryByText(words["planning.value.byWhom"])).not.toBeInTheDocument();
  });
});

describe("how much a result says", () => {
  it("says how much was left out, and whether it is final", async () => {
    open();
    const found = await says("Compared: 80% of the plan, in 2 periods");
    expect(found).toHaveTextContent("Left out: 250 without a record, and 150 whose sales");
    expect(found).toHaveTextContent(words["planning.value.provisional"]);
    expect(found).toHaveTextContent("Compared on 01/20/2027. New periods and corrections");
    expect(found).not.toHaveTextContent("Little to go by");
    cleanup();
    results = () => ({ ...measured, final: true, missing: [0, 0], censored: [0, 0] });
    open();
    expect(await says("Compared: 100% of the plan")).toHaveTextContent("Nothing was left out.");
    expect(await card()).toHaveTextContent("This result does not change any more.");
    expect(await card()).not.toHaveTextContent(words["planning.value.provisional"]);
  });

  it("warns when little was compared", async () => {
    results = () => ({ ...measured, missing: [900, 900] });
    open();
    await says(words["planning.value.thin.series"]);
    cleanup();
    results = () => ({ ...measured, periods: ["2027-01-04"], compared: [800] });
    open();
    await says(words["planning.value.thin.periods"]);
  });

  it("says when nothing could be compared", async () => {
    results = () => ({
      ...measured,
      sold: [0, 0],
      compared: [0, 0],
      forecast_error: error(0, 0),
      plan_error: error(0, 0),
      added: error(0, 0),
    });
    open(approver);
    const found = await says(words["planning.value.nothing"]);
    expect(within(found).queryAllByRole("definition")).toEqual([]);
    expect(screen.queryByText(words["planning.value.byWhom"])).not.toBeInTheDocument();
  });

  it("rounds the part that was compared down", () => {
    const almost = { ...measured, compared: [99_999], missing: [1], censored: [0] };
    expect(coverageOf(almost).part).toBe(0.999);
    expect(coverageOf(uncompared).part).toBe(0);
    expect(thinness(measured)).toBeUndefined();
    expect(thinness({ ...measured, compared: [1], missing: [1], censored: [0] })).toBeUndefined();
  });

  it("names no direction that the number on screen does not show", () => {
    expect(directionOf({ percent: 0.04, units: 900 })).toBe("same");
    expect(directionOf({ percent: -0.05, units: -900 })).toBe("further"); // "-0.1" on screen
    expect(directionOf({ percent: null, units: 0.2 })).toBe("closer");
  });
});

describe("without a result", () => {
  it.each([
    ["period", "The comparison can begin on 01/11/2027."],
    ["demand", "its demand has not arrived"],
    ["published_late", "it was published after the periods that count had begun"],
    ["demand_late", "did not arrive in time"],
    ["level", "There is no result at this level."],
    [null, "Once a plan is frozen, it is compared with what was sold"],
    [undefined, "Once a plan is frozen, it is compared with what was sold"],
  ] as const)("says why there is none: %s", async (awaits, text) => {
    const expected_from = awaits === "period" ? "2027-01-11" : null;
    results = () => ({ ...uncompared, awaits, expected_from });
    open();
    const found = await says(text);
    expect(within(found).queryByRole("combobox")).not.toBeInTheDocument(); // nothing to choose from
  });

  it("keeps the levels when the one chosen has none", async () => {
    results = (of) => (of === "" ? measured : { ...uncompared, awaits: "level" });
    open();
    fireEvent.change(await level(), { target: { value: "location.1" } });
    await says(words["planning.value.awaits.level"]);
    fireEvent.change(await level(), { target: { value: "" } });
    await says(words["planning.value.headline.closer"]);
  });

  it("can be read again after a failure, and the page goes on without it", async () => {
    results = () => Response.json({ code: "unexpected" }, { status: 500 });
    open();
    const found = await says(words["planning.value.unread"]);
    expect(await screen.findByRole("treegrid")).toBeInTheDocument();
    results = () => measured;
    fireEvent.click(within(found).getByRole("button", { name: words["common.retry"] }));
    await says(words["planning.value.headline.closer"]);
    expect(found).toContainElement(document.activeElement as HTMLElement);
  });
});

describe("for everybody", () => {
  it("works by keyboard, with nothing for axe to say", async () => {
    results = () => ({ ...measured, adjusters: [adjuster("ana", 30), adjuster("bia", -10)] });
    open(approver);
    const found = await says(words["planning.value.headline.closer"]);
    const stops = [...found.querySelectorAll("select, button, summary, [tabindex='0']")];
    expect(stops.map((one) => one.tagName)).toEqual(["SELECT", "SUMMARY", "DIV"]);
    expect(stops[2]).toHaveAccessibleName(words["planning.value.byPeriod"]); // to scroll it
    fireEvent.click(within(found).getByText(words["planning.value.byPeriod"]));
    expect(await axeViolations()).toEqual([]);
  });

  it.each(LOCALES)("speaks %s", async (locale: Locale) => {
    localStorage.setItem(LOCALE_STORAGE_KEY, locale);
    words = catalogues[locale];
    open();
    const found = await says(words["planning.value.headline.closer"]);
    expect(within(found).getAllByRole("definition")[0]).toHaveTextContent(
      locale === "pt-BR" ? "26,7%" : /26[.,]7\s?%/,
    );
    expect(found).toHaveTextContent(words["planning.value.others"]);
    expect(found).not.toHaveTextContent("planning.value");
  });
});
