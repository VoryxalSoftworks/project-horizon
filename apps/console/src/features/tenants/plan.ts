/** A plan and its limits: what is in force, and what a change does to them. */
import type { Plan, PlanChange, TenantDetail } from "./api";

/** The two limits that can be a tenant's own, by the name of the meter each is compared with. */
export const LIMITS = {
  active_series: "active_series_limit",
  planner_seats: "planner_seats_limit",
} as const;
export type LimitedMeter = keyof typeof LIMITS;
export const LIMITED = Object.keys(LIMITS) as LimitedMeter[];

/** The largest number the service takes for a limit (the database's integer). */
export const MAX_LIMIT = 2_147_483_647;

/** The plan and limits of a tenant, in the form of a change; undefined before its first plan. */
export function planOf({ plan }: TenantDetail): PlanChange | undefined {
  if (plan === null) return undefined;
  const { active_series_limit, planner_seats_limit } = plan;
  return { plan: plan.plan, active_series_limit, planner_seats_limit };
}

export function isSame(a: PlanChange | undefined, b: PlanChange | undefined): boolean {
  if (a === undefined || b === undefined) return a === b;
  return a.plan === b.plan && LIMITED.every((meter) => a[LIMITS[meter]] === b[LIMITS[meter]]);
}

/** The limit that holds for a meter, and whether it is the plan's: a tenant's own limit wins over it. */
export function limitIn(
  change: PlanChange,
  meter: LimitedMeter,
  plans: readonly Plan[],
): { limit: number | undefined; isPlans: boolean } {
  const own = change[LIMITS[meter]];
  if (own !== null) return { limit: own, isPlans: false };
  return { limit: plans.find((one) => one.plan === change.plan)?.[LIMITS[meter]], isPlans: true };
}

/** The meters whose peak of this month is already over the limit that the change gives. */
export function overLimit(
  change: PlanChange,
  { usage }: TenantDetail,
  plans: readonly Plan[],
): LimitedMeter[] {
  return LIMITED.filter((meter) => {
    const peak = usage.find((one) => one.meter === meter)?.peak ?? 0;
    const { limit } = limitIn(change, meter, plans);
    return limit !== undefined && peak > limit;
  });
}

/** Whether the change is to a smaller plan, which keeps frozen plans for less time unless a contract says how long. */
export function keepsLess(
  change: PlanChange,
  { plan }: TenantDetail,
  plans: readonly Plan[],
): boolean {
  if (plan === null || plan.frozen_plan_years !== null) return false;
  const place = (name: string) => plans.findIndex((one) => one.plan === name);
  return place(change.plan) < place(plan.plan);
}

/** What was typed for a limit: null for an empty field (the plan's), undefined for what is no limit. */
export function parseLimit(typed: string): number | null | undefined {
  const text = typed.trim();
  if (text === "") return null;
  if (!/^\d+$/.test(text)) return undefined;
  const value = Number(text);
  return value >= 1 && value <= MAX_LIMIT ? value : undefined;
}
