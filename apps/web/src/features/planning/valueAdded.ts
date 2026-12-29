/** What the edits of a frozen plan did to its error (05-planning-engine §6): the call behind its card, and how its
 * numbers are read. */
import type { components } from "@horizon/api-client-ts";

import { api } from "../../api/client";
import { body } from "@horizon/web-kit/lib";
import type { DemandType, Level } from "./view";

export type ValueAdded = components["schemas"]["FvaOut"];
export type Adjuster = components["schemas"]["AdjusterOut"];
export type Share = components["schemas"]["ShareOut"];

/** Without a level, each series counts on its own. */
export function readValueAdded(
  planId: string,
  level: Level | undefined,
  type: DemandType | undefined,
): Promise<ValueAdded> {
  return body(
    api.GET("/v1/plan-versions/{plan_version_id}/fva", {
      params: {
        path: { plan_version_id: planId },
        query: { hierarchy: level?.hierarchy, level: level?.level, demand_type: type },
      },
    }),
  );
}

/** Whether edits brought the numbers closer to what was sold, as far as the number on screen tells: one decimal. */
export function directionOf({ percent, units }: Share): "closer" | "further" | "same" {
  const value = percent ?? units;
  if (Math.round(Math.abs(value) * 10) === 0) return "same";
  return value > 0 ? "closer" : "further";
}

const sum = (values: number[]) => values.reduce((all, one) => all + one, 0);

export interface Coverage {
  /** Series, each once in each period. */
  compared: number;
  missing: number;
  censored: number;
  /** The part compared, from 0 to 1, rounded down: all of it only when nothing was left out. */
  part: number;
}

export function coverageOf(found: ValueAdded): Coverage {
  const [compared, missing, censored] = [
    sum(found.compared),
    sum(found.missing),
    sum(found.censored),
  ];
  const all = compared + missing + censored;
  return {
    compared,
    missing,
    censored,
    part: all === 0 ? 0 : Math.floor((1000 * compared) / all) / 1000,
  };
}

/** Why a result says little; undefined when it says enough. */
export function thinness(found: ValueAdded): "periods" | "series" | undefined {
  if (coverageOf(found).part < 0.5) return "series";
  return found.periods.length === 1 ? "periods" : undefined;
}

/** The reader, then the others by address, then those without a name as one. Never by result: this is no ranking. */
export function inOrder(adjusters: Adjuster[], reader: string): Adjuster[] {
  const place = ({ person }: Adjuster) => {
    if (person === null) return 3;
    if (person.user_id === reader) return 0;
    return person.email === null ? 2 : 1;
  };
  const name = ({ person }: Adjuster) => person?.email ?? person?.user_id ?? "";
  return [...adjusters].sort(
    (one, other) => place(one) - place(other) || name(one).localeCompare(name(other)),
  );
}
