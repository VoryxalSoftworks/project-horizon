/** The demand review of a plan inside the app, against an API that keeps one and refuses as the backend does
 * (`planning/http/demand_review.py`). */
import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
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
import { answer, plan, planApi, PLAN_ID, type GridQuery } from "./fixtures";
import { deadlineOf, fieldOf, type DemandReview } from "./reviews";

const PAGE = `/plans/${PLAN_ID}`;
const ROOT = `/api/v1/plan-versions/${PLAN_ID}`;
const planner = meFixture({
  user_id: "user-1",
  permissions: ["data.read", "consensus.edit", "comments.write"],
});
const ana = meFixture({ user_id: "ana", permissions: ["data.read", "stages.approve"] });
const viewer = meFixture({ user_id: "eva", permissions: ["data.read"] });

/** The members, by address, and whether they may approve. */
const MEMBERS: Record<string, boolean> = { ana: true, andre: true, antonio: false, bruno: true };
const person = (user_id: string) => ({ user_id, email: `${user_id}@acme.test` });
const owner = (user_id: string, signed_at: string | null = null) => ({
  ...person(user_id),
  signed_at,
});
const SIGNED = "2027-01-05T12:00:00Z";
const HOUR = 3_600_000;
const later = (hours: number) => new Date(Date.now() + hours * HOUR).toISOString();

let provider: FakeProvider;
let session: Session;
let made: Plan;
let revision: number;
let review: DemandReview | null;
/** The plan's newest edit, and the newest one that the grid's numbers include. */
let newest: number;
let applied: number;
let sets: { owners: string[]; due_at: string }[];
let signs: { seq: number; version: string | null }[];
let searches: URLSearchParams[];
/** Runs once as a sign-off or a change arrives: what somebody else does first, or an answer that is lost. */
let before: ((change: () => Response) => Response) | undefined;
let unread: boolean;

const refuse = (code: string, status = 409) => Response.json({ code }, { status });
const reviewOf = (change: Partial<DemandReview> = {}): DemandReview => ({
  plan_version_id: PLAN_ID,
  plan_status: made.status,
  due_at: later(48),
  overdue: false,
  round: 1,
  seq: newest,
  owners: [owner("ana"), owner("bruno")],
  set_by: person("user-1"),
  set_at: SIGNED,
  ...change,
});
const shown = () =>
  review === null
    ? refuse("demand_review_not_found", 404)
    : Response.json(
        { ...review, plan_status: made.status, seq: newest },
        { headers: { ETag: `"${String(revision)}"` } },
      );

/** An edit of somebody else, which the numbers have once they are read again. */
const editedMeanwhile = () => {
  newest += 1;
  applied = newest;
  if (review !== null)
    review = { ...review, owners: review.owners.map(({ user_id }) => owner(user_id)) };
};

function signed(me: Me, seq: number, version: string | null): Response {
  if (version !== `"${String(revision)}"`) return refuse("precondition_failed", 412);
  if (made.status !== "draft") return refuse("plan_version_wrong_state");
  if (review?.owners.every(({ user_id }) => user_id !== me.user_id) ?? true)
    return refuse("forbidden", 403);
  if (applied < newest) return refuse("adjustments_pending");
  if (seq !== newest) return refuse("demand_review_stale");
  const owners = (review?.owners ?? []).map((one) =>
    one.user_id === me.user_id ? { ...one, signed_at: SIGNED } : one,
  );
  review = reviewOf({ ...review, owners });
  if (owners.every(({ signed_at }) => signed_at !== null)) {
    made = { ...made, status: "in_review" };
    revision += 1;
  }
  return shown();
}

async function api(request: Request, me: Me): Promise<Response> {
  const { pathname, searchParams } = new URL(request.url);
  const path = pathname.slice(ROOT.length);
  const first = (change: () => Response) => {
    const then = before;
    before = undefined;
    return then === undefined ? change() : then(change);
  };
  if (pathname === ROOT) return Response.json(made, { headers: { ETag: `"${String(revision)}"` } });
  if (path === "/people") {
    searches.push(searchParams);
    const start = searchParams.get("q") ?? "";
    const items = Object.entries(MEMBERS)
      .filter(([name, may]) => name.startsWith(start) && (may || !searchParams.has("may_approve")))
      .map(([name]) => person(name));
    return Response.json({ items });
  }
  if (path === "/demand-review" && request.method === "GET")
    return unread ? new Response("bad gateway", { status: 502 }) : shown();
  if (path === "/demand-review") {
    const body = (await request.clone().json()) as { owners: string[]; due_at: string };
    sets.push(body);
    return first(() => {
      if (made.status !== "draft") return refuse("plan_version_wrong_state");
      review = reviewOf({ due_at: body.due_at, owners: body.owners.map((one) => owner(one)) });
      return shown();
    });
  }
  if (path === "/demand-review:sign-off") {
    const { seq } = (await request.clone().json()) as { seq: number };
    const version = request.headers.get("If-Match");
    signs.push({ seq, version });
    return first(() => signed(me, seq, version));
  }
  if (path === "/grid:query") {
    const found = answer((await request.clone().json()) as GridQuery);
    return Response.json({ ...found, seq: applied, pending: applied < newest });
  }
  if (path === "/adjustments")
    return Response.json({
      items: Array.from({ length: newest }, (_, place) => {
        const seq = newest - place;
        return {
          ...{ id: `edit-${String(seq)}`, seq, base_seq: seq - 1, operation: "set_total" },
          ...{ value: 10, undoes: null, carried_from: null, rule: "proportional" },
          ...{ reference_periods: null, basis: null, scope: [], demand_type: null },
          ...{ first: "2027-01-04", last: "2027-01-04", reason: "Feira", created_by: "user-9" },
          ...{ created_at: SIGNED, status: seq > applied ? "pending" : "applied" },
          ...{ series: 1, delta: 1, error_code: null },
        };
      }),
      next_cursor: null,
    });
  return planApi(pathname, made) ?? apiFor(me)(request);
}

function open(me: Me, path = PAGE) {
  provider.api = (request) => api(request, me);
  return openApp(path, session);
}
const card = () => screen.findByRole("region", { name: ptBR["planning.review.title"] });
const button = (name: string) => screen.findByRole("button", { name });
const click = async (name: string) => {
  fireEvent.click(await button(name));
};
const focused = (element: HTMLElement | null) =>
  waitFor(() => {
    expect(element).toHaveFocus();
  });
/** The button to sign, once the numbers are there. */
const ready = async () => {
  const found = await button(ptBR["planning.review.sign"]);
  await waitFor(() => {
    expect(found).toHaveAttribute("aria-disabled", "false");
  });
  return found;
};
const search = () => screen.findByRole("combobox", { name: ptBR["planning.review.search"] });
const type = async (words: string) => {
  fireEvent.change(await search(), { target: { value: words } });
};
const deadline = (value: string) => {
  fireEvent.change(screen.getByLabelText(ptBR["planning.review.deadline"]), { target: { value } });
};

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  provider = fakeProvider();
  session = new Session();
  made = plan;
  revision = 1;
  newest = applied = 0;
  review = null;
  [sets, signs, searches] = [[], [], []];
  before = undefined;
  unread = false;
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

describe("setting a demand review", () => {
  it("a planner finds approvers and sets the owners and the deadline", async () => {
    open(planner);
    await click(ptBR["planning.review.set"]);
    await type("an");
    const people = await screen.findByRole("listbox", { name: ptBR["planning.review.people"] });
    expect(
      within(people)
        .getAllByRole("option")
        .map((one) => one.textContent),
    ).toEqual(["ana@acme.test", "andre@acme.test"]); // antonio may not approve
    expect(searches.map((one) => one.get("may_approve"))).toEqual(["true"]);
    fireEvent.click(within(people).getByText("ana@acme.test"));
    const due = fieldOf(new Date(Date.now() + 72 * HOUR));
    deadline(due);
    await click(ptBR["planning.review.save"]);
    const said = await screen.findByText(ptBR["planning.review.said.set"]);
    await focused(said.parentElement);
    expect(sets).toEqual([{ owners: ["ana"], due_at: new Date(due).toISOString() }]);
    expect(await card()).toHaveTextContent("ana@acme.test");
  });

  it("says what is missing and sends nothing", async () => {
    open(planner);
    await click(ptBR["planning.review.set"]);
    await focused(await screen.findByRole("form", { name: ptBR["planning.review.set"] }));
    await click(ptBR["planning.review.save"]);
    expect(await screen.findByText(ptBR["planning.review.owners.missing"])).toBeInTheDocument();
    expect(screen.getByText(ptBR["planning.review.deadline.missing"])).toBeInTheDocument();
    await focused(await search());
    deadline(fieldOf(new Date(Date.now() - 48 * HOUR)));
    await click(ptBR["planning.review.save"]);
    expect(await screen.findByText(ptBR["planning.review.deadline.range"])).toBeInTheDocument();
    expect(sets).toEqual([]);
  });

  it("says that other owners make everybody sign again", async () => {
    review = reviewOf({ due_at: later(-5), overdue: true, owners: [owner("ana", SIGNED)] });
    const before = review.due_at;
    open(planner);
    await click(ptBR["planning.review.change"]);
    await search();
    expect(screen.queryByText(ptBR["planning.review.restarts"])).not.toBeInTheDocument();
    await type("br");
    fireEvent.click(await screen.findByRole("option", { name: "bruno@acme.test" }));
    expect(screen.getByText(ptBR["planning.review.restarts"])).toBeInTheDocument();
    await click(ptBR["planning.review.save"]);
    await screen.findByText(ptBR["planning.review.said.set"]);
    expect(sets).toEqual([{ owners: ["ana", "bruno"], due_at: before }]); // which passed, and stays
  });

  it("keeps the form after a refusal, and closes it when the plan was submitted meanwhile", async () => {
    review = reviewOf();
    open(planner);
    await click(ptBR["planning.review.change"]);
    await search();
    before = () => refuse("unknown_review_owner", 422);
    await click(ptBR["planning.review.save"]);
    expect(
      await screen.findByText(ptBR["planning.review.error.unknown_review_owner"]),
    ).toBeInTheDocument();
    made = { ...made, status: "in_review" };
    await click(ptBR["planning.review.save"]);
    expect(await screen.findByText(ptBR["planning.review.said.noDraft"])).toBeInTheDocument();
    await waitFor(() => {
      expect(
        screen.queryByRole("button", { name: ptBR["planning.review.change"] }),
      ).not.toBeInTheDocument();
    });
  });

  it("shows a change whose answer was lost once the form is closed", async () => {
    open(planner);
    await click(ptBR["planning.review.set"]);
    await type("an");
    fireEvent.click(await screen.findByRole("option", { name: "ana@acme.test" }));
    deadline(fieldOf(new Date(Date.now() + 72 * HOUR)));
    before = (change) => {
      change();
      return new Response("bad gateway", { status: 502 });
    };
    await click(ptBR["planning.review.save"]);
    expect(await screen.findByText(ptBR["planning.error.outcome_unknown"])).toBeInTheDocument();
    await waitFor(async () => {
      expect(await button(ptBR["common.close"])).toBeEnabled();
    });
    await click(ptBR["common.close"]);
    expect(await screen.findByText(ptBR["planning.review.unsigned"])).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: ptBR["planning.move.submit"] }),
    ).not.toBeInTheDocument();
  });

  it.each([
    ["a planner on a draft", planner, "draft", true],
    ["a planner on a plan in review", planner, "in_review", false],
    ["who only reads", viewer, "draft", false],
  ])("is or is not offered to %s", async (_, me, status, isOffered) => {
    made = { ...made, status };
    review = reviewOf();
    open(me);
    await within(await card()).findByText("ana@acme.test");
    const change = screen.queryByRole("button", { name: ptBR["planning.review.change"] });
    expect(change !== null).toBe(isOffered);
  });

  it("shows no card to who only reads a plan without a review", async () => {
    open(viewer);
    await screen.findByRole("treegrid");
    expect(
      screen.queryByRole("region", { name: ptBR["planning.review.title"] }),
    ).not.toBeInTheDocument();
  });

  it("takes a deadline in the browser's time zone, in the future and within a year", () => {
    const now = new Date("2027-01-10T12:00:00Z");
    expect(deadlineOf("", now)).toEqual({ wrong: "missing" });
    const soon = new Date("2027-01-10T12:01:00Z");
    expect(deadlineOf(fieldOf(soon), now)).toEqual({ dueAt: soon.toISOString() });
    expect(deadlineOf(fieldOf(now), now)).toEqual({ wrong: "range" });
    expect(deadlineOf(fieldOf(new Date("2028-01-12T12:00:00Z")), now)).toEqual({ wrong: "range" });
  });
});

describe("the state of a demand review", () => {
  it("shows who signed, who has not and the deadline", async () => {
    review = reviewOf({ owners: [owner("ana", SIGNED), { ...owner("gone"), email: null }] });
    open(viewer);
    const shownCard = await card();
    const day = new Intl.DateTimeFormat("pt-BR").format(new Date(review.due_at));
    expect(shownCard).toHaveTextContent(`Prazo: ${day}`);
    expect(shownCard).toHaveTextContent("1 de 2 responsáveis assinaram");
    const [first, second] = within(shownCard).getAllByRole("listitem");
    expect(first).toHaveTextContent(/ana@acme\.test.*Assinou em 05\/01\/2027/);
    expect(second).toHaveTextContent(
      `${ptBR["planning.review.noAddress"]}${ptBR["planning.review.unsigned"]}`,
    );
    expect(shownCard).not.toHaveTextContent(ptBR["planning.review.overdue"]);
    expect(within(shownCard).queryByRole("button")).not.toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
  });

  it("says that the deadline has passed", async () => {
    review = reviewOf({ due_at: later(-1), overdue: true });
    open(viewer);
    expect(await card()).toHaveTextContent(ptBR["planning.review.overdue"]);
  });

  it("says when it cannot be read, and asks again", async () => {
    unread = true;
    review = reviewOf();
    open(viewer);
    expect(await screen.findByText(ptBR["planning.review.unread"])).toBeInTheDocument();
    unread = false;
    fireEvent.click(within(await card()).getByRole("button", { name: ptBR["common.retry"] }));
    expect(await screen.findByText("ana@acme.test")).toBeInTheDocument();
    await focused(screen.getByText(ptBR["planning.review.said.read"]).parentElement);
  });
});

describe("signing off", () => {
  it("signs the seq of the numbers on the screen", async () => {
    newest = applied = 4;
    review = reviewOf();
    open(ana);
    fireEvent.click(await ready());
    const form = await screen.findByRole("form", { name: ptBR["planning.review.sign"] });
    expect(form).toHaveTextContent(ptBR["planning.review.about"]);
    expect(form).not.toHaveTextContent(ptBR["planning.review.narrowed"]);
    expect(signs).toEqual([]); // not before it is confirmed
    await click(ptBR["planning.review.confirm"]);
    expect(await screen.findByText(ptBR["planning.review.said.signed"])).toBeInTheDocument();
    expect(signs).toEqual([{ seq: 4, version: '"1"' }]);
    expect(
      screen.queryByRole("button", { name: ptBR["planning.review.sign"] }),
    ).not.toBeInTheDocument();
  });

  it("sends the plan to review with the last one", async () => {
    review = reviewOf({ owners: [owner("ana"), owner("bruno", SIGNED)] });
    open(ana);
    fireEvent.click(await ready());
    await click(ptBR["planning.review.confirm"]);
    expect(await screen.findByText(ptBR["planning.review.said.sent"])).toBeInTheDocument();
    expect(await screen.findByText(ptBR["planning.status.in_review"])).toBeInTheDocument();
  });

  it("says that the sign-off is of the whole plan when the view has less", async () => {
    review = reviewOf();
    open(ana, `${PAGE}?first=2027-01-11`);
    fireEvent.click(await ready());
    expect(await screen.findByText(ptBR["planning.review.narrowed"])).toBeInTheDocument();
  });

  it("says that the plan changed and reads it again", async () => {
    review = reviewOf();
    open(ana);
    fireEvent.click(await ready());
    await screen.findByRole("form", { name: ptBR["planning.review.sign"] });
    editedMeanwhile(); // while the confirmation is open
    await click(ptBR["planning.review.confirm"]);
    const said = await screen.findByText(ptBR["planning.review.said.stale"]);
    await focused(said.parentElement);
    expect(
      screen.queryByRole("button", { name: ptBR["planning.review.confirm"] }),
    ).not.toBeInTheDocument();
    fireEvent.click(await ready()); // the new numbers are there
    await click(ptBR["planning.review.confirm"]);
    await screen.findByText(ptBR["planning.review.said.signed"]);
    expect(signs.map(({ seq }) => seq)).toEqual([0, 1]);
  });

  it("asks nothing when the plan changed before the button was pressed", async () => {
    review = reviewOf();
    open(ana);
    const sign = await ready();
    editedMeanwhile();
    fireEvent.click(sign);
    expect(await screen.findByText(ptBR["planning.review.said.stale"])).toBeInTheDocument();
    expect(signs).toEqual([]);
  });

  it("does not offer to sign numbers that are being read or applied", async () => {
    [newest, applied] = [2, 1];
    review = reviewOf();
    open(ana);
    const sign = await button(ptBR["planning.review.sign"]);
    await screen.findByRole("treegrid");
    expect(sign).toHaveAttribute("aria-disabled", "true");
    expect(sign).toHaveAccessibleDescription(ptBR["planning.review.notYet"]);
    fireEvent.click(sign);
    expect(
      screen.queryByRole("form", { name: ptBR["planning.review.sign"] }),
    ).not.toBeInTheDocument();
    applied = 2;
    await waitFor(
      () => {
        expect(sign).toHaveAttribute("aria-disabled", "false");
      },
      { timeout: 4000 },
    );
  });

  it.each([
    ["the first", [owner("ana"), owner("bruno")], ptBR["planning.review.said.signed"]],
    ["the last", [owner("ana")], ptBR["planning.review.said.sent"]],
  ])("finds out whether a lost answer signed: %s owner", async (_, owners, words) => {
    review = reviewOf({ owners });
    open(ana);
    fireEvent.click(await ready());
    before = (change) => {
      change();
      return new Response("bad gateway", { status: 502 });
    };
    await click(ptBR["planning.review.confirm"]);
    expect(await screen.findByText(words)).toBeInTheDocument();
    expect(signs).toHaveLength(1);
  });

  it("can be tried again after a failure that signed nothing", async () => {
    review = reviewOf();
    open(ana);
    fireEvent.click(await ready());
    before = () => new Response("bad gateway", { status: 502 });
    await click(ptBR["planning.review.confirm"]);
    expect(await screen.findByText(ptBR["planning.error.outcome_unknown"])).toBeInTheDocument();
    await click(ptBR["planning.review.confirm"]);
    expect(await screen.findByText(ptBR["planning.review.said.signed"])).toBeInTheDocument();
  });

  it("closes the confirmation when the plan was submitted and sent back meanwhile", async () => {
    review = reviewOf();
    open(ana);
    fireEvent.click(await ready());
    await screen.findByRole("form", { name: ptBR["planning.review.sign"] });
    revision += 2;
    await click(ptBR["planning.review.confirm"]);
    expect(await screen.findByText(/Este plano mudou enquanto isso/)).toBeInTheDocument();
    expect(
      screen.queryByRole("form", { name: ptBR["planning.review.sign"] }),
    ).not.toBeInTheDocument();
    expect(review.owners.every(({ signed_at }) => signed_at === null)).toBe(true);
  });

  it("says that somebody else owns the review now", async () => {
    review = reviewOf();
    open(ana);
    fireEvent.click(await ready());
    await screen.findByRole("form", { name: ptBR["planning.review.sign"] });
    review = reviewOf({ owners: [owner("bruno")], round: 2 });
    await click(ptBR["planning.review.confirm"]);
    expect(await screen.findByText(ptBR["planning.review.said.gone"])).toBeInTheDocument();
  });

  it("is not offered to who is no owner", async () => {
    review = reviewOf({ owners: [owner("bruno")] });
    open(ana);
    await card();
    await screen.findByRole("treegrid");
    expect(
      screen.queryByRole("button", { name: ptBR["planning.review.sign"] }),
    ).not.toBeInTheDocument();
  });
});

describe("by keyboard", () => {
  it("chooses, removes and saves, and the focus is never lost", async () => {
    open(planner);
    const opener = await button(ptBR["planning.review.set"]);
    fireEvent.click(opener); // Enter on a button
    const form = await screen.findByRole("form", { name: ptBR["planning.review.set"] });
    await focused(form);
    const field = await search();
    await type("an");
    await screen.findByRole("listbox");
    const active = () =>
      document.getElementById(field.getAttribute("aria-activedescendant") ?? "")?.textContent;
    expect(active()).toBe("ana@acme.test");
    fireEvent.keyDown(field, { key: "ArrowDown" });
    expect(active()).toBe("andre@acme.test");
    expect(await axeViolations()).toEqual([]);
    fireEvent.keyDown(field, { key: "Enter" });
    expect(field).toHaveValue("");
    expect(sets).toEqual([]); // it chose, and sent nothing
    await click("Remover andre@acme.test");
    await focused(field);
    await type("br");
    await screen.findByRole("option", { name: "bruno@acme.test" });
    fireEvent.keyDown(field, { key: "Escape" });
    expect(field).toHaveValue("");
    fireEvent.click(await button(ptBR["common.close"]));
    await focused(await button(ptBR["planning.review.set"]));
  });

  it("signs, and the focus goes to what is said", async () => {
    review = reviewOf();
    open(ana);
    fireEvent.click(await ready());
    await focused(await screen.findByRole("form", { name: ptBR["planning.review.sign"] }));
    expect(await axeViolations()).toEqual([]);
    fireEvent.click(await button(ptBR["common.close"]));
    await focused(await ready());
    fireEvent.click(await ready());
    fireEvent.submit(await screen.findByRole("form", { name: ptBR["planning.review.sign"] }));
    await focused((await screen.findByText(ptBR["planning.review.said.signed"])).parentElement);
  });
});
