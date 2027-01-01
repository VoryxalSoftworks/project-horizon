import { useCallback, useEffect, useState } from "react";
import { ApiError } from "@horizon/web-kit/lib";

import { getCopy, type Copy } from "./api";
import { isSettled } from "./copies";

/** How often the copy that is being prepared is read: often at first, then less, since others may be before it. */
export const OFTEN_MS = 2_000;
export const SELDOM_MS = 15_000;
export const OFTEN_FOR_MS = 2 * 60_000;

/** Asking again gets the same answer. Any other failure may pass. */
const FINAL = new Set([
  "supplier_copy_not_found",
  "forbidden",
  "unauthenticated",
  "validation_failed",
]);

export interface Followed {
  /** What is known of each copy, by id. */
  copies: ReadonlyMap<string, Copy>;
  /** The problem code of the last read, when it failed. */
  code?: string;
  /** Reads them all again. */
  refresh: () => void;
}

const NONE: ReadonlyMap<string, Copy> = new Map();

/**
 * Reads copies until each is prepared. The worker prepares them in the order of `ids`, so only the first that is not
 * ready is read: one request at a time, however many there are. Nothing is read while the page is hidden, but for the
 * first time.
 */
export function useCopies(ids: readonly string[]): Followed {
  const [round, setRound] = useState(0);
  const key = `${String(round)}/${ids.join()}`;
  const [state, setState] = useState<{
    key: string;
    copies: ReadonlyMap<string, Copy>;
    code?: string;
  }>({
    key: "",
    copies: NONE,
  });

  useEffect(() => {
    const wanted = key
      .slice(key.indexOf("/") + 1)
      .split(",")
      .filter(Boolean);
    const since = Date.now();
    const copies = new Map<string, Copy>();
    let current = true;
    let timer: ReturnType<typeof setTimeout> | undefined; // undefined while one is read, and once nothing more is
    const wait = () => {
      timer = setTimeout(
        () => {
          if (document.hidden) wait();
          else void look();
        },
        Date.now() - since < OFTEN_FOR_MS ? OFTEN_MS : SELDOM_MS,
      );
    };
    const look = async () => {
      clearTimeout(timer);
      timer = undefined;
      for (const id of wanted) {
        const seen = copies.get(id);
        if (seen !== undefined && isSettled(seen)) continue;
        try {
          const copy = await getCopy(id);
          if (!current) return;
          copies.set(id, copy);
          setState({ key, copies: new Map(copies) });
          if (isSettled(copy)) continue;
        } catch (error) {
          if (!current) return;
          const code = error instanceof ApiError ? error.code : "unexpected";
          setState({ key, copies: new Map(copies), code });
          if (FINAL.has(code)) return;
        }
        wait();
        return;
      }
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
  }, [key]);

  const refresh = useCallback(() => {
    setRound((before) => before + 1);
  }, []);
  const sameCopies = state.key.slice(state.key.indexOf("/")) === key.slice(key.indexOf("/"));
  return {
    copies: sameCopies ? state.copies : NONE,
    code: sameCopies ? state.code : undefined,
    refresh,
  };
}
