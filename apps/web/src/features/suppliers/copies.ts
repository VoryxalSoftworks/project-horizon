/** What the screens say of a copy, and what they compare to say it. */
import type { Forecast } from "@horizon/web-kit/forecast";

import type { Copy, Plan, Share } from "./api";

/** The copy as the supplier's table takes it, once it is prepared. */
export function forecastOf(copy: Copy): Forecast | undefined {
  const { name, by_location, periods, until, lines } = copy;
  if (periods === null || until === null || lines === null) return undefined;
  return { name, by_location, periods, until, lines };
}

/** How many items a copy has: those of its share that are in the plan. It holds while both have the same revision. */
export function itemsIn(copy: Copy, share: Share): number {
  const places = share.by_location ? (share.locations?.length ?? 1) : 1;
  return share.lines / places - (copy.missing?.length ?? 0);
}

/** Whether a plan was published after the one that the copy has. */
export function hasNewerPlan(copy: Copy, last: Plan | undefined): boolean {
  return (
    last?.published_at != null &&
    last.id !== copy.plan_version_id &&
    Date.parse(last.published_at) > Date.parse(copy.plan_published_at)
  );
}

/** Whether the API would refuse to send it, as far as this browser knows. An edit of the plan is for the API to see. */
export function isOutdated(copy: Copy, share: Share, last: Plan | undefined): boolean {
  return (
    share.ended_at !== null ||
    share.revision !== copy.share_revision ||
    last?.id !== copy.plan_version_id
  );
}

/** Nothing more happens to it by itself. */
export function isSettled({ status }: Copy): boolean {
  return status !== "preparing";
}
