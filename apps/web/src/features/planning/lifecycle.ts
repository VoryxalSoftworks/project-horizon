/** The steps of a plan version's life that a person takes (05-planning-engine §2), and the calls behind them. */
import type { components } from "@horizon/api-client-ts";

import { api } from "../../api/client";
import type { Permission } from "../../auth/me";
import { body } from "../../lib/apiError";
import { isLater } from "../../lib/runs";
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
 * published, not which one is now. */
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

/** What a new version of a plan can stand on. */
export interface Forecasts {
  /** The plan's own run; undefined when it could not be read. */
  own?: Run;
  /** Its scope's published run, when that is another one. */
  newer?: Run;
  /** Whether the scope's published run is known. */
  known: boolean;
}

/** Never fails: a copy on the plan's own run needs neither answer. */
export async function forecastsFor(plan: Plan): Promise<Forecasts> {
  const [own, published] = await Promise.all([
    body(
      api.GET("/v1/forecast-runs/{run_id}", { params: { path: { run_id: plan.run_id } } }),
    ).catch(() => undefined),
    currentRuns().then(
      (runs) => runs.find(({ scope }) => scope === plan.scope),
      () => undefined,
    ),
  ]);
  return {
    own,
    newer: published?.id === plan.run_id ? undefined : published,
    known: published !== undefined,
  };
}

/** A new version with the edits of `planId`, on the run `runId` or, without one, on the same. Sent again with the same
 * key, it makes one. */
export function copyPlan(
  planId: string,
  name: string,
  runId: string | undefined,
  key: string,
): Promise<Plan> {
  return body(
    api.POST("/v1/plan-versions/{plan_version_id}:copy", {
      params: { path: { plan_version_id: planId }, header: { "Idempotency-Key": key } },
      body: { name, run_id: runId },
    }),
  );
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
