import { useEffect, useMemo, useState } from "react";

import { live, NOT_LIVE, type LiveTopic } from "../../lib/live";
import type { Plan } from "./api";
import type { Level, Path } from "./view";

/** A cell, whatever rows a view puts it in; without `start`, the whole row. */
export interface Place {
  path: { hierarchy: string; level: number; code: string | null }[];
  start: string | null;
}

export interface PersonHere {
  user_id: string;
  email: string | null;
  editing: boolean;
  at: Place | null;
}

export interface LivePlan {
  /** Undefined while nothing is live. */
  now?: {
    seq: number;
    /** Every edit up to this one has ended. */
    settled: number;
    status: Plan["status"];
    /** When its demand review was set or signed last; null without one. */
    reviewed_at: string | null;
    /** Seconds over which the reads of those who have the plan open are spread. */
    pace: number;
  };
  /** The others who have the plan open; empty when it is not known. */
  people: PersonHere[];
  /** Of them all, also those not in `people`. */
  count: number;
  move: (at: Place | null, editing: boolean) => void;
}

/** A plan version, live: how it is now and who else has it open. */
export function useLivePlan(planId: string): LivePlan {
  const topic = `plan_version:${planId}`;
  const [heard, setHeard] = useState<{ topic: string; now: LiveTopic }>();
  useEffect(
    () =>
      live.follow(topic, (now) => {
        setHeard({ topic, now });
      }),
    [topic],
  );
  const { connected, state, people, count } = heard?.topic === topic ? heard.now : NOT_LIVE;
  return useMemo(
    () => ({
      now: connected ? (state as unknown as LivePlan["now"]) : undefined,
      people: (people ?? []) as PersonHere[],
      count: people === null ? 0 : count,
      move: (at, editing) => {
        live.move(topic, at, editing);
      },
    }),
    [topic, connected, state, people, count],
  );
}

export const placeOf = (levels: Level[], path: Path, start?: string): Place => ({
  path: path.flatMap((code, place) => {
    const level = levels[place];
    return level === undefined ? [] : [{ ...level, code }];
  }),
  start: start ?? null,
});

/** The same for the same cell: a row under other rows is the same one where those only say what it is in. */
export function placeKey({ path, start }: Place): string {
  const lowest = path.filter(
    (node) =>
      !path.some(
        (other) =>
          other.hierarchy === node.hierarchy && other.level < node.level && other.code !== null,
      ),
  );
  const nodes = lowest.map(({ hierarchy, level, code }) => [hierarchy, level, code]);
  return JSON.stringify([nodes.map((node) => JSON.stringify(node)).sort(), start]);
}

/** The people on each cell, by `placeKey`. */
export function byPlace(people: PersonHere[]): ReadonlyMap<string, PersonHere[]> {
  const found = new Map<string, PersonHere[]>();
  for (const person of people) {
    if (person.at === null) continue;
    const key = placeKey(person.at);
    found.set(key, [...(found.get(key) ?? []), person]);
  }
  return found;
}
