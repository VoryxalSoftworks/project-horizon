/** The steps of a plan version's life that a person takes (05-planning-engine §2), and the calls behind them. */
import type { components } from "@horizon/api-client-ts";

import { api } from "../../api/client";
import type { Permission } from "../../auth/me";
import { body } from "../../lib/apiError";
import type { Plan } from "./api";

export type Run = components["schemas"]["RunOut"];

export const MOVES = ["submit", "reopen", "publish", "freeze"] as const;
export type Move = (typeof MOVES)[number];

interface Step {
  from: string;
  to: string;
  permission: Permission;
  /** Who took it last. Sending back records nobody. */
  by?: "submitted_by" | "published_by" | "frozen_by";
}

export const STEPS: Record<Move, Step> = {
  submit: { from: "draft", to: "in_review", permission: "consensus.edit", by: "submitted_by" },
  reopen: { from: "in_review", to: "draft", permission: "plans.publish" },
  publish: { from: "in_review", to: "published", permission: "plans.publish", by: "published_by" },
  freeze: { from: "published", to: "frozen", permission: "plans.publish", by: "frozen_by" },
};

/** What the person may do with the plan as it is. */
export function movesFor(plan: Plan, can: (permission: Permission) => boolean): Move[] {
  return MOVES.filter((move) => plan.status === STEPS[move].from && can(STEPS[move].permission));
}

/** The API's answers for a plan that someone moved first. */
const MOVED_FIRST = new Set(["precondition_failed", "plan_version_wrong_state"]);

/** After a step that failed with `code`: whether it was taken all the same, by this person. The plan is where the step
 * leads, and names them; sending back names nobody, so there only a lost answer counts. */
export function wasMoved(plan: Plan, move: Move, userId: string, code: string): boolean {
  const { to, by } = STEPS[move];
  if (plan.status !== to) return false;
  return by === undefined ? !MOVED_FIRST.has(code) : plan[by] === userId;
}

/** A plan as a confirmation shows it. */
export interface Seen {
  plan: Plan;
  /** Its revision, which the step names: the API refuses it when someone moved the plan since. */
  version: string;
  /** For a publication: the version of the scope that it replaces. */
  replaces?: Plan;
}

export async function readPlan(planId: string): Promise<Seen> {
  const call = api.GET("/v1/plan-versions/{plan_version_id}", {
    params: { path: { plan_version_id: planId } },
  });
  const plan = await body(call);
  const { response } = await call;
  return { plan, version: response.headers.get("ETag") ?? "" };
}

/** The scope's published version: there is one at most. */
export async function publishedPlan(scope: string): Promise<Plan | undefined> {
  const { items } = await body(
    api.GET("/v1/plan-versions", { params: { query: { scope, status: "published", limit: 1 } } }),
  );
  return items[0];
}

export function movePlan({ plan, version }: Seen, move: Move): Promise<Plan> {
  const params = {
    params: { path: { plan_version_id: plan.id }, header: { "If-Match": version } },
  };
  switch (move) {
    case "submit":
      return body(api.POST("/v1/plan-versions/{plan_version_id}:submit", params));
    case "reopen":
      return body(api.POST("/v1/plan-versions/{plan_version_id}:reopen", params));
    case "publish":
      return body(api.POST("/v1/plan-versions/{plan_version_id}:publish", params));
    case "freeze":
      return body(api.POST("/v1/plan-versions/{plan_version_id}:freeze", params));
  }
}

const RUNS = 1000; // the most that one request reads

/** Each scope's published run, by scope: the only one that a plan can be made from. The API tells which runs were ever
 * published, and a run is replaced only by one with a later first period or, with the same one, a later start. */
export async function currentRuns(): Promise<Run[]> {
  const { items } = await body(
    api.GET("/v1/forecast-runs", { params: { query: { status: "completed", limit: RUNS } } }),
  );
  const current = new Map<string, Run>();
  for (const run of items) {
    if (run.published_at === null) continue;
    const other = current.get(run.scope);
    if (other === undefined || isLater(run, other)) current.set(run.scope, run);
  }
  return [...current.values()].sort((one, other) => one.scope.localeCompare(other.scope));
}

function isLater(run: Run, other: Run): boolean {
  if (run.as_of !== other.as_of) return run.as_of > other.as_of;
  const [start, otherStart] = [Date.parse(run.created_at), Date.parse(other.created_at)];
  return start === otherStart ? run.id > other.id : start > otherStart;
}

/** The plans on a run that are still being worked on. */
export async function openPlansOn(run: Run): Promise<Plan[]> {
  const found = await Promise.all(
    (["draft", "in_review"] as const).map((status) =>
      body(
        api.GET("/v1/plan-versions", {
          params: { query: { scope: run.scope, status, limit: 100 } },
        }),
      ),
    ),
  );
  return found.flatMap(({ items }) => items).filter((plan) => plan.run_id === run.id);
}

/** Sent again with the same key, it makes one plan. */
export function createPlan(runId: string, name: string, key: string): Promise<Plan> {
  return body(
    api.POST("/v1/plan-versions", {
      params: { header: { "Idempotency-Key": key } },
      body: { run_id: runId, name },
    }),
  );
}
