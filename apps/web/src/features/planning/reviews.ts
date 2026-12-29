/** The demand review of a plan (05-planning-engine §2.1): the calls behind its card, and the times of its form. */
import type { components } from "@horizon/api-client-ts";
import { ApiError, body } from "@horizon/web-kit/lib";

import { api } from "../../api/client";

export type DemandReview = components["schemas"]["DemandReviewOut"];
export type ReviewOwner = components["schemas"]["ReviewOwnerOut"];

export const MAX_OWNERS = 10;
const FURTHEST_MS = 366 * 24 * 60 * 60 * 1000;

/** A review with the revision of its plan, which a sign-off names. */
export interface Reviewed {
  review: DemandReview;
  version: string;
}

type Answer = Promise<{ data?: DemandReview; error?: unknown; response: Response }>;

async function reviewed(call: Answer): Promise<Reviewed> {
  const review = await body(call);
  const { response } = await call;
  return { review, version: response.headers.get("ETag") ?? "" };
}

const of = (planId: string) => ({ path: { plan_version_id: planId } });

/** null for a plan that has none. */
export async function readReview(planId: string): Promise<Reviewed | null> {
  try {
    return await reviewed(
      api.GET("/v1/plan-versions/{plan_version_id}/demand-review", { params: of(planId) }),
    );
  } catch (error) {
    if (error instanceof ApiError && error.code === "demand_review_not_found") return null;
    throw error;
  }
}

/** The same again changes nothing. */
export function setReview(planId: string, owners: string[], dueAt: string): Promise<Reviewed> {
  return reviewed(
    api.PUT("/v1/plan-versions/{plan_version_id}/demand-review", {
      params: of(planId),
      body: { owners, due_at: dueAt },
    }),
  );
}

/** Signs off the numbers that the plan has after its edit `seq`. */
export function signOff(planId: string, seq: number, version: string): Promise<Reviewed> {
  return reviewed(
    api.POST("/v1/plan-versions/{plan_version_id}/demand-review:sign-off", {
      params: { ...of(planId), header: { "If-Match": version } },
      body: { seq },
    }),
  );
}

export const ownerOf = (review: DemandReview, userId: string): ReviewOwner | undefined =>
  review.owners.find((one) => one.user_id === userId);

/** Whether a review has these owners and no others: any others make everybody sign again. */
export function sameOwners(review: DemandReview, userIds: string[]): boolean {
  const now = new Set(review.owners.map((one) => one.user_id));
  return now.size === userIds.length && userIds.every((one) => now.has(one));
}

/** A time as a `datetime-local` field has it, in the browser's zone: "2027-01-20T18:00". */
export function fieldOf(time: Date): string {
  return new Date(time.getTime() - time.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
}

/** The field's text as the API takes it, or why it cannot be a deadline. */
export function deadlineOf(
  typed: string,
  now: Date,
): { dueAt: string } | { wrong: "missing" | "range" } {
  const time = new Date(typed);
  if (typed === "" || Number.isNaN(time.getTime())) return { wrong: "missing" };
  const ahead = time.getTime() - now.getTime();
  return ahead > 0 && ahead <= FURTHEST_MS ? { dueAt: time.toISOString() } : { wrong: "range" };
}
