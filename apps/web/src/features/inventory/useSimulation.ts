import { useCallback, useEffect, useState } from "react";
import { ApiError } from "@horizon/web-kit/lib";

import { getSimulation, type Simulation } from "./simulations";

/** How often one that runs is read: often at first, then less, since it may wait for a forecast run. */
export const OFTEN_MS = 5_000;
export const SELDOM_MS = 30_000;
export const OFTEN_FOR_MS = 5 * 60_000;
/** More than its workflow may take: one that still runs then was lost. */
export const GIVE_UP_MS = 6 * 60 * 60_000;

/** Asking again gets the same answer. Any other failure may pass. */
const FINAL = new Set([
  "simulation_not_found",
  "forbidden",
  "outside_data_scope",
  "unauthenticated",
  "validation_failed",
]);

export interface Followed {
  value?: Simulation;
  /** The problem code of the last read, when it failed. A value read before stays. */
  code?: string;
  /** It has not ended, and nothing more is read until `refresh`. */
  stopped: boolean;
  refresh: () => void;
}

/** Reads a simulation at once and until it ends; after the first read, only while the page is visible. Nothing without
 * an `id`. */
export function useSimulation(id: string | undefined): Followed {
  const [round, setRound] = useState(0);
  const [state, setState] = useState<Omit<Followed, "refresh"> & { id?: string }>({
    stopped: false,
  });

  useEffect(() => {
    if (id === undefined) return;
    const since = Date.now();
    let current = true;
    let timer: ReturnType<typeof setTimeout> | undefined; // undefined while it is read, and once nothing more is
    const next = () => {
      const pause = Date.now() - since < OFTEN_FOR_MS ? OFTEN_MS : SELDOM_MS;
      timer = setTimeout(() => {
        if (document.hidden) next();
        else void look();
      }, pause);
    };
    const look = async () => {
      clearTimeout(timer);
      timer = undefined;
      const late = Date.now() - since >= GIVE_UP_MS;
      try {
        const value = await getSimulation(id);
        if (!current) return;
        const runs = value.status === "running";
        setState({ id, value, stopped: runs && late });
        if (!runs || late) return;
      } catch (error) {
        if (!current) return;
        const code = error instanceof ApiError ? error.code : "unexpected";
        const stopped = late || FINAL.has(code);
        setState((before) => ({
          id,
          value: before.id === id ? before.value : undefined,
          code,
          stopped,
        }));
        if (stopped) return;
      }
      next();
    };
    const onVisible = () => {
      if (!document.hidden && timer !== undefined) void look(); // the person is back: no more waiting
    };
    document.addEventListener("visibilitychange", onVisible);
    void look();
    return () => {
      current = false;
      document.removeEventListener("visibilitychange", onVisible);
      clearTimeout(timer);
    };
  }, [id, round]);

  const refresh = useCallback(() => {
    setRound((before) => before + 1);
  }, []);
  const { value, code, stopped } = state.id === id ? state : { stopped: false };
  return { value, code, stopped, refresh };
}
