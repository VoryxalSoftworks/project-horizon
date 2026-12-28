/** A plan's life inside the app: made from the published forecast, and moved by who may, against an API that keeps the
 * plans and refuses as the backend does. */
import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Me } from "../auth/me";
import { Session } from "../auth/session";
import type { Plan } from "../features/planning/api";
import {
  answer,
  plan as draft,
  planApi,
  PLAN_ID,
  type GridQuery,
} from "../features/planning/fixtures";
import type { Run } from "../features/planning/lifecycle";
import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { openApp } from "../test/app";
import { axeViolations } from "../test/axe";
import { ptBR } from "../test/intl";
import { apiFor, meFixture } from "../test/me";
import { fakeProvider, type FakeProvider } from "../test/provider";

const PAGE = `/plans/${PLAN_ID}`;
const planner = meFixture({
  roles: ["demand-planner"],
  permissions: ["data.read", "consensus.edit"],
});
const approver = meFixture({
  user_id: "user-2",
  roles: ["approver"],
  permissions: ["data.read", "plans.publish"],
});
const both = meFixture({
  roles: ["demand-planner", "approver"],
  permissions: ["data.read", "consensus.edit", "plans.publish"],
});

const run: Run = {
  id: draft.run_id,
  scope: "default",
  status: "completed",
  snapshot_id: "01a2a8bc-0000-7000-8000-0000000000aa",
  inventory_snapshot_id: null,
  as_of: "2027-01-04",
  horizon: 52,
  configuration_sha256: "0".repeat(64),
  compared_run_id: null,
  pins: [],
  created_at: "2026-12-23T10:00:00Z",
  finished_at: "2026-12-23T11:00:00Z",
  error_code: null,
  published_at: "2026-12-23T11:00:00Z",
};

/** From, to and stamp of each step, as the backend has them. */
const LIFE: Record<string, [string, string, string?]> = {
  submit: ["draft", "in_review", "submitted"],
  reopen: ["in_review", "draft"],
  publish: ["in_review", "published", "published"],
  freeze: ["published", "frozen", "frozen"],
};

let provider: FakeProvider;
let session: Session;
let plans: Map<string, { plan: Plan; revision: number }>;
let runs: Run[];
let unread: boolean; // whether reading a plan fails now
let made: { key: string | null; body: unknown }[];
/** Runs once, as the next change arrives: what someone else does first, or an answer that is lost. */
let before: ((change: () => Response) => Response) | undefined;

const keep = (change: Partial<Plan>, revision = 1) => {
  const plan = { ...draft, ...change };
  plans.set(plan.id, { plan, revision });
  return plan;
};
const refuse = (code: string, status: number) => Response.json({ code }, { status });

function move(id: string, name: string, tag: string | null, by: string): Response {
  const kept = plans.get(id);
  const life = LIFE[name];
  if (kept === undefined || life === undefined) return refuse("plan_version_not_found", 404);
  if (tag !== `"${String(kept.revision)}"`) return refuse("precondition_failed", 412);
  const [from, to, stamp] = life;
  if (kept.plan.status !== from) return refuse("plan_version_wrong_state", 409);
  const now = "2026-12-24T15:00:00Z";
  if (to === "published")
    for (const { plan, revision } of plans.values())
      if (plan.status === "published" && plan.scope === kept.plan.scope)
        keep({ ...plan, status: "superseded", superseded_at: now }, revision + 1);
  const stamps = stamp === undefined ? {} : { [`${stamp}_at`]: now, [`${stamp}_by`]: by };
  return Response.json(keep({ ...kept.plan, status: to, ...stamps }, kept.revision + 1));
}

async function api(request: Request, me: Me): Promise<Response> {
  const { pathname, searchParams } = new URL(request.url);
  const first = (change: () => Response) => {
    const then = before;
    before = undefined;
    return then === undefined ? change() : then(change);
  };
  if (pathname === "/api/v1/plan-versions" && request.method === "POST") {
    const body = (await request.clone().json()) as { run_id: string; name: string };
    const key = request.headers.get("Idempotency-Key");
    const again = made.find((one) => one.key === key);
    made.push({ key, body });
    return first(() => {
      if (body.run_id !== runs[0]?.id) return refuse("run_not_published", 409);
      const id = "01a2a8bc-0000-7000-8000-0000000000ff";
      if (again === undefined || !plans.has(id)) keep({ id, ...body, version: 9 });
      return Response.json(plans.get(id)?.plan, { status: 201 });
    });
  }
  if (pathname === "/api/v1/plan-versions") {
    const items = [...plans.values()]
      .map(({ plan }) => plan)
      .filter((plan) =>
        (["scope", "status"] as const).every(
          (name) => !searchParams.has(name) || searchParams.get(name) === plan[name],
        ),
      );
    return Response.json({ items, next_cursor: null });
  }
  if (pathname === "/api/v1/forecast-runs")
    return Response.json({ items: runs, next_cursor: null });
  const [, id = "", name] = /^\/api\/v1\/plan-versions\/([^/:]+)(?::(\w+))?$/.exec(pathname) ?? [];
  if (name !== undefined)
    return first(() => move(id, name, request.headers.get("If-Match"), me.user_id));
  const kept = plans.get(id);
  if (kept !== undefined && unread) return new Response("bad gateway", { status: 502 });
  if (kept !== undefined)
    return Response.json(kept.plan, { headers: { ETag: `"${String(kept.revision)}"` } });
  if (pathname.endsWith("/grid:query"))
    return Response.json(answer((await request.clone().json()) as GridQuery));
  return planApi(pathname) ?? apiFor(me)(request);
}

function open(path: string, me: Me) {
  provider.api = (request) => api(request, me);
  return openApp(path, session);
}

const button = (name: string) => screen.findByRole("button", { name });
const click = async (name: string) => {
  fireEvent.click(await button(name));
};
/** The confirmation of a step, once it is open. */
const asked = async (step: "submit" | "reopen" | "publish" | "freeze") => {
  await click(ptBR[`planning.move.${step}`]);
  return screen.findByRole("form", { name: ptBR[`planning.move.${step}`] });
};
/** The focus moves in an effect, which may run after the element is there to be found. */
const focused = (element: HTMLElement | null) =>
  waitFor(() => {
    expect(element).toHaveFocus();
  });
const statusOf = (id = PLAN_ID) => plans.get(id)?.plan.status;

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  provider = fakeProvider();
  session = new Session();
  plans = new Map();
  runs = [run];
  made = [];
  unread = false;
  before = undefined;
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

describe("making a plan", () => {
  const fill = async (name: string) => {
    fireEvent.change(await screen.findByLabelText(ptBR["planning.plans.name"]), {
      target: { value: name },
    });
  };

  it("makes a plan from the published forecast and submits it", async () => {
    const router = open("/plans", planner);
    await click(ptBR["planning.new.title"]);
    expect(await screen.findByText(/começa em 04\/01\/2027 e tem 52 períodos/)).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
    await click(ptBR["planning.new.create"]);
    expect(await screen.findByText(ptBR["planning.new.nameMissing"])).toBeInTheDocument();
    expect(made).toEqual([]);

    await fill("  Fevereiro ");
    await click(ptBR["planning.new.create"]);
    expect(await screen.findByRole("heading", { name: "Fevereiro" })).toBeInTheDocument();
    expect(made[0]?.body).toEqual({ run_id: run.id, name: "Fevereiro" });
    const id = router.state.location.pathname.split("/").at(-1);

    expect(await asked("submit")).toHaveTextContent(ptBR["planning.about.submit"]);
    expect(statusOf(id)).toBe("draft"); // not before it is confirmed
    await click(ptBR["planning.confirm.submit"]);
    expect(await screen.findByText(ptBR["planning.moved.submit"])).toBeInTheDocument();
    expect(statusOf(id)).toBe("in_review");
    expect(screen.getByText("Enviado em 24/12/2026 por você")).toBeInTheDocument();
  });

  it("offers the run in force of each scope, not one that was superseded", async () => {
    const older = { ...run, id: "old", as_of: "2026-12-07", created_at: "2026-12-24T10:00:00Z" };
    const late = { ...run, id: "earlier-start", created_at: "2026-12-22T10:00:00Z" };
    const never = { ...run, id: "never", as_of: "2027-02-01", published_at: null };
    runs = [run, never, older, late, { ...run, id: "other", scope: "export", horizon: 13 }];
    open("/plans", planner);
    await click(ptBR["planning.new.title"]);
    const scope = await screen.findByLabelText(ptBR["planning.plans.scope"]);
    expect(
      within(scope)
        .getAllByRole("option")
        .map((one) => one.textContent),
    ).toEqual(["default", "export"]);
    await fill("Fevereiro");
    fireEvent.change(scope, { target: { value: "export" } });
    expect(await screen.findByText(/tem 13 períodos/)).toBeInTheDocument();
    fireEvent.change(scope, { target: { value: "default" } });
    await click(ptBR["planning.new.create"]);
    await screen.findByRole("heading", { name: "Fevereiro" });
    expect(made[0]?.body).toMatchObject({ run_id: run.id });
  });

  it("shows the plans already on the run", async () => {
    keep({ name: "Janeiro A" });
    keep({ id: "2", name: "Janeiro B", status: "in_review" });
    keep({ id: "3", name: "Dezembro", run_id: "another" });
    keep({ id: "4", name: "Publicado", status: "published" });
    open("/plans", planner);
    await click(ptBR["planning.new.title"]);
    const form = await screen.findByRole("form", { name: ptBR["planning.new.title"] });
    expect(await within(form).findByText(/Já há 2 planos em andamento/)).toBeInTheDocument();
    expect(
      within(form)
        .getAllByRole("link")
        .map((one) => one.textContent),
    ).toEqual(["Janeiro A", "Janeiro B"]);
  });

  it("sends the same key when it tries again, and another for another name", async () => {
    open("/plans", planner);
    await click(ptBR["planning.new.title"]);
    await fill("Fevereiro");
    before = (change) => {
      change();
      return new Response("bad gateway", { status: 502 }); // made, and the answer is lost
    };
    await click(ptBR["planning.new.create"]);
    await screen.findByRole("alert");
    before = () => refuse("idempotency_key_in_use", 409);
    await click(ptBR["planning.new.create"]);
    expect(
      await screen.findByText(ptBR["planning.error.idempotency_key_in_use"]),
    ).toBeInTheDocument();
    await fill("Fevereiro 2");
    await click(ptBR["planning.new.create"]);
    await screen.findByRole("heading", { level: 1, name: /Fevereiro/ });
    const [first, second, third] = made.map(({ key }) => key);
    expect(first).toMatch(/^[0-9a-f-]{36}$/);
    expect(second).toBe(first);
    expect(third).not.toBe(first);
  });

  it("shows the newer forecast when one was published meanwhile, and keeps the name", async () => {
    open("/plans", planner);
    await click(ptBR["planning.new.title"]);
    await fill("Fevereiro");
    await screen.findByText(/04\/01\/2027/);
    runs = [{ ...run, id: "newer", as_of: "2027-02-01" }, run];
    await click(ptBR["planning.new.create"]);
    expect(await screen.findByText(ptBR["planning.error.run_not_published"])).toBeInTheDocument();
    expect(await screen.findByText(/01\/02\/2027/)).toBeInTheDocument();
    expect(screen.getByLabelText(ptBR["planning.plans.name"])).toHaveValue("Fevereiro");
    await click(ptBR["planning.new.create"]);
    expect(await screen.findByRole("heading", { name: "Fevereiro" })).toBeInTheDocument();
  });

  it("keeps one key for each plan asked for, also after another name", async () => {
    open("/plans", planner);
    await click(ptBR["planning.new.title"]);
    for (const name of ["A", "B", "A"]) {
      await fill(name);
      before = () => new Response("bad gateway", { status: 502 });
      const count = made.length;
      await click(ptBR["planning.new.create"]);
      await waitFor(async () => {
        expect(made).toHaveLength(count + 1);
        expect(await button(ptBR["common.close"])).toBeEnabled();
      });
    }
    const [first, second, third] = made.map(({ key }) => key);
    expect(second).not.toBe(first);
    expect(third).toBe(first);
  });

  it("shows a plan that was made though its answer was lost", async () => {
    open("/plans", planner);
    await click(ptBR["planning.new.title"]);
    await fill("Fevereiro");
    before = (change) => {
      change();
      return new Response("bad gateway", { status: 502 });
    };
    await click(ptBR["planning.new.create"]);
    expect(await screen.findByText(/Já há um plano em andamento/)).toBeInTheDocument();
  });

  it("never makes the plan in another scope than the one chosen", async () => {
    runs = [run, { ...run, id: "other", scope: "export" }];
    open("/plans", planner);
    await click(ptBR["planning.new.title"]);
    fireEvent.change(await screen.findByLabelText(ptBR["planning.plans.scope"]), {
      target: { value: "export" },
    });
    await fill("Fevereiro");
    runs = [run];
    before = () => refuse("run_not_published", 409);
    await click(ptBR["planning.new.create"]);
    expect(await screen.findByText(ptBR["planning.new.scopeGone"])).toBeInTheDocument();
    await click(ptBR["planning.new.create"]);
    expect(made).toHaveLength(1);
  });

  it("cannot be closed while it is sent, and stays away once the person left", async () => {
    let answerNow = () => {};
    const held = new Promise<void>((resolve) => (answerNow = resolve));
    const router = open("/plans", planner);
    const next = provider.api;
    provider.api = async (request) => {
      if (request.method === "POST" && request.url.endsWith("/plan-versions")) await held;
      return next(request);
    };
    await click(ptBR["planning.new.title"]);
    await fill("Fevereiro");
    await click(ptBR["planning.new.create"]);
    await waitFor(async () => {
      expect(await button(ptBR["planning.new.title"])).toBeDisabled();
    });
    expect(await button(ptBR["common.close"])).toBeDisabled();
    fireEvent.click(screen.getByRole("link", { name: ptBR["review.navLabel"] }));
    await screen.findByRole("heading", { name: ptBR["review.runs.title"] });
    answerNow();
    await waitFor(() => {
      expect(made).toHaveLength(1);
    });
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(router.state.location.pathname).toBe("/forecast-runs");
  });

  it("says that no forecast is published, and closes", async () => {
    runs = [{ ...run, published_at: null }];
    open("/plans", planner);
    await click(ptBR["planning.new.title"]);
    expect(await screen.findByText(ptBR["planning.new.noRun"])).toBeInTheDocument();
    await click(ptBR["planning.new.title"]);
    expect(screen.queryByText(ptBR["planning.new.noRun"])).not.toBeInTheDocument();
  });

  it("is not offered to who may not make one", async () => {
    keep({});
    open("/plans", approver);
    await screen.findByRole("link", { name: "Janeiro" });
    expect(
      screen.queryByRole("button", { name: ptBR["planning.new.title"] }),
    ).not.toBeInTheDocument();
  });
});

describe("moving a plan", () => {
  /** A demand review that somebody gave the plan. */
  const reviewed = () => {
    const person = { user_id: "user-2", email: "ana@acme.test" };
    return Response.json({
      ...{ plan_version_id: PLAN_ID, plan_status: "draft", round: 1, seq: 0, overdue: false },
      ...{ due_at: "2027-01-20T18:00:00Z", set_at: "2026-12-24T15:00:00Z", set_by: person },
      owners: [{ ...person, signed_at: null }],
    });
  };
  const steps = ["submit", "reopen", "publish", "freeze"] as const;

  it.each([
    ["draft", planner, ["submit"]],
    ["draft", approver, []],
    ["in_review", planner, []],
    ["in_review", approver, ["reopen", "publish"]],
    ["published", planner, []],
    ["published", approver, ["freeze"]],
    ["superseded", both, []],
    ["frozen", both, []],
    ["draft", both, ["submit"]],
    ["in_review", both, ["reopen", "publish"]],
    ["published", both, ["freeze"]],
    ["draft", meFixture(), []],
    ["in_review", meFixture(), []],
    ["published", meFixture(), []],
  ])("offers of a plan that is %s only the steps the person may take", async (status, me, may) => {
    keep({ status });
    open(PAGE, me);
    await screen.findByRole("heading", { name: "Janeiro" });
    // The step to submit waits until the plan is known to have no demand review.
    await waitFor(() => {
      const offered = steps.filter(
        (step) => screen.queryByRole("button", { name: ptBR[`planning.move.${step}`] }) !== null,
      );
      expect(offered).toEqual(may);
    });
  });

  it("publishes, and names the version it replaces", async () => {
    keep({ status: "in_review", submitted_at: "2026-12-24T13:00:00Z", submitted_by: "user-1" });
    keep({ id: "old", name: "Dezembro", version: 2, status: "published" });
    keep({ id: "other", name: "Exportação", scope: "export", status: "published" });
    open(PAGE, approver);
    const form = await asked("publish");
    await focused(form);
    expect(form).toHaveTextContent(ptBR["planning.about.publish"]);
    expect(form).toHaveTextContent("Dezembro, versão 2");
    expect(form).not.toHaveTextContent(ptBR["planning.about.replacesNewer"]);
    expect(form).not.toHaveTextContent(ptBR["planning.about.own"]);
    expect(await axeViolations()).toEqual([]);
    await click(ptBR["planning.confirm.publish"]);
    const said = await screen.findByText(ptBR["planning.moved.publish"]);
    await focused(said.parentElement);
    expect([statusOf(), statusOf("old"), statusOf("other")]).toEqual([
      "published",
      "superseded",
      "published",
    ]);
    expect(screen.queryByRole("form")).not.toBeInTheDocument();
    expect(await button(ptBR["planning.move.freeze"])).toBeInTheDocument();
  });

  it("says that nothing is replaced, and that the reader submitted the plan", async () => {
    keep({ status: "in_review", submitted_by: "user-1" });
    open(PAGE, both);
    const form = await asked("publish");
    expect(form).toHaveTextContent(ptBR["planning.about.replacesNone"]);
    expect(form).toHaveTextContent(ptBR["planning.about.own"]);
  });

  it("warns before a newer version is replaced", async () => {
    keep({ status: "in_review" });
    keep({ id: "new", name: "Fevereiro", version: 4, status: "published" });
    open(PAGE, approver);
    expect(await asked("publish")).toHaveTextContent(ptBR["planning.about.replacesNewer"]);
  });

  it("sends back, and freezes after saying that it cannot be undone", async () => {
    keep({ status: "in_review" });
    open(PAGE, approver);
    await asked("reopen");
    await click(ptBR["planning.confirm.reopen"]);
    expect(await screen.findByText(ptBR["planning.moved.reopen"])).toBeInTheDocument();
    expect(statusOf()).toBe("draft");
    cleanup();

    keep({ status: "published" });
    open(PAGE, approver);
    expect(await asked("freeze")).toHaveTextContent(ptBR["planning.about.freeze"]);
    await click(ptBR["planning.confirm.freeze"]);
    expect(await screen.findByText(ptBR["planning.moved.freeze"])).toBeInTheDocument();
    expect(statusOf()).toBe("frozen");
  });

  it("does nothing when the confirmation is closed, and gives the focus back", async () => {
    keep({ status: "published" });
    open(PAGE, approver);
    await asked("freeze");
    await click(ptBR["common.close"]);
    await waitFor(async () => {
      expect(await button(ptBR["planning.move.freeze"])).toHaveFocus();
    });
    expect(statusOf()).toBe("published");
  });

  it("shows the new state when someone moved the plan before the confirmation opens", async () => {
    keep({ status: "in_review" });
    open(PAGE, approver);
    await button(ptBR["planning.move.publish"]);
    keep({ status: "draft" }, 2);
    await click(ptBR["planning.move.publish"]);
    expect(await screen.findByRole("alert")).toHaveTextContent("agora é: Rascunho");
    expect(screen.queryByRole("form")).not.toBeInTheDocument();
    expect(statusOf()).toBe("draft");
  });

  it.each(["precondition_failed", "plan_version_wrong_state"])(
    "shows the new state when someone moves the plan first: %s",
    async (code) => {
      keep({ status: "in_review" });
      open(PAGE, approver);
      await asked("publish");
      before = () => {
        keep({ status: "published", published_by: "user-9" }, 2);
        return refuse(code, code === "precondition_failed" ? 412 : 409);
      };
      await click(ptBR["planning.confirm.publish"]);
      expect(await screen.findByRole("alert")).toHaveTextContent("agora é: Publicado");
      expect(screen.queryByText(ptBR["planning.moved.publish"])).not.toBeInTheDocument();
    },
  );

  it("says why a plan with a demand review is not submitted, and shows the review", async () => {
    keep({ status: "draft" });
    open(PAGE, planner);
    await asked("submit");
    const next = provider.api;
    provider.api = (request) =>
      request.url.endsWith("/demand-review") ? Promise.resolve(reviewed()) : next(request);
    before = () => refuse("demand_review_open", 409);
    await click(ptBR["planning.confirm.submit"]);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["planning.error.demand_review_open"],
    );
    expect(statusOf()).toBe("draft");
    expect(await screen.findByText("ana@acme.test")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: ptBR["planning.move.submit"] }),
    ).not.toBeInTheDocument();
  });

  it("offers no submission with a demand review, nor while it is not known", async () => {
    keep({ status: "draft" });
    let reads: () => Response = () => new Response("bad gateway", { status: 502 });
    open(PAGE, planner);
    const next = provider.api;
    provider.api = (request) =>
      request.url.endsWith("/demand-review") ? Promise.resolve(reads()) : next(request);
    const submit = () => screen.queryByRole("button", { name: ptBR["planning.move.submit"] });
    expect(await screen.findByText(ptBR["planning.review.unread"])).toBeInTheDocument();
    expect(submit()).not.toBeInTheDocument();
    reads = reviewed;
    await click(ptBR["common.retry"]);
    expect(await screen.findByText("ana@acme.test")).toBeInTheDocument();
    expect(submit()).not.toBeInTheDocument();
  });

  it("never publishes a plan that was sent back and submitted again meanwhile", async () => {
    keep({ status: "in_review" });
    open(PAGE, approver);
    await asked("publish");
    keep({ status: "in_review" }, 3); // the same state, another revision
    await click(ptBR["planning.confirm.publish"]);
    expect(await screen.findByRole("alert")).toHaveTextContent("agora é: Em revisão");
    expect(statusOf()).toBe("in_review");
    await asked("publish");
    await click(ptBR["planning.confirm.publish"]);
    expect(await screen.findByText(ptBR["planning.moved.publish"])).toBeInTheDocument();
  });

  it("publishes nothing when another version was published meanwhile, however often it is pressed", async () => {
    keep({ status: "in_review" });
    open(PAGE, approver);
    await asked("publish");
    keep({ id: "new", name: "Fevereiro", version: 4, status: "published" });
    const confirm = await button(ptBR["planning.confirm.publish"]);
    fireEvent.click(confirm);
    const alert = await screen.findByText(ptBR["planning.error.replaced_plan_changed"]);
    fireEvent.click(confirm);
    expect(confirm).not.toBeInTheDocument();
    await focused(alert.parentElement);
    expect([statusOf(), statusOf("new")]).toEqual(["in_review", "published"]);
    expect(await asked("publish")).toHaveTextContent("Fevereiro, versão 4");
    await click(ptBR["planning.confirm.publish"]);
    expect(await screen.findByText(ptBR["planning.moved.publish"])).toBeInTheDocument();
    expect(statusOf("new")).toBe("superseded");
  });

  it("never says that a plan replaces itself: someone published it first", async () => {
    keep({ status: "in_review" });
    open(PAGE, approver);
    await asked("publish");
    keep({ status: "published", published_by: "user-9" }, 2);
    await click(ptBR["planning.confirm.publish"]);
    expect(await screen.findByRole("alert")).toHaveTextContent("agora é: Publicado");
    expect(screen.queryByRole("form")).not.toBeInTheDocument();
  });

  it("does not take someone else's step for the reader's", async () => {
    keep({ status: "in_review" });
    open(PAGE, approver);
    await asked("reopen");
    keep({ status: "draft" }, 2);
    await click(ptBR["planning.confirm.reopen"]);
    expect(await screen.findByRole("alert")).toHaveTextContent("agora é: Rascunho");
    expect(screen.queryByText(ptBR["planning.moved.reopen"])).not.toBeInTheDocument();
  });

  it("says that it cannot tell when the plan cannot be read after a lost answer", async () => {
    keep({ status: "in_review" });
    open(PAGE, approver);
    await asked("publish");
    before = (change) => {
      change();
      unread = true;
      return new Response("bad gateway", { status: 502 });
    };
    await click(ptBR["planning.confirm.publish"]);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["planning.error.outcome_unknown"],
    );
    unread = false;
    await click(ptBR["planning.confirm.publish"]); // taken already: not again
    expect(await screen.findByText(ptBR["planning.moved.publish"])).toBeInTheDocument();
    expect(plans.get(PLAN_ID)?.revision).toBe(2);
  });

  it("reads the plan after a lost answer: taken or not", async () => {
    keep({ status: "in_review" });
    open(PAGE, approver);
    await asked("publish");
    before = () => new Response("bad gateway", { status: 502 }); // it never arrived
    await click(ptBR["planning.confirm.publish"]);
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["planning.error.generic"]);
    expect(screen.getByRole("form")).toBeInTheDocument(); // can be sent again
    before = (change) => {
      change();
      return new Response("bad gateway", { status: 502 }); // taken
    };
    await click(ptBR["planning.confirm.publish"]);
    expect(await screen.findByText(ptBR["planning.moved.publish"])).toBeInTheDocument();
    expect(statusOf()).toBe("published");
  });

  it("says that the person may not take the step any more", async () => {
    keep({ status: "in_review" });
    open(PAGE, approver);
    await asked("publish");
    before = () => refuse("forbidden", 403);
    await click(ptBR["planning.confirm.publish"]);
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["planning.error.forbidden"]);
    for (const step of steps)
      expect(
        screen.queryByRole("button", { name: ptBR[`planning.move.${step}`] }),
      ).not.toBeInTheDocument();
  });
});
