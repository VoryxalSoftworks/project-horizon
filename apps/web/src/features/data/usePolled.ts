import { useCallback, useEffect, useState } from "react";
import { ApiError } from "@horizon/web-kit/lib";

/** How often what is not settled is read again, and for how many times in a row. */
export const POLL_MS = 2000;
export const POLL_LIMIT = 150; // five minutes

/** Asking again gets the same answer. Any other failure, such as a busy server's, may pass. */
const FINAL = new Set([
  "upload_not_found",
  "batch_not_found",
  "forbidden",
  "unauthenticated",
  "validation_failed",
]);

export interface Polled<T> {
  value?: T;
  /** The problem code of the last read, when it failed. A value read before stays. */
  code?: string;
  /** Not settled, and nothing more is read until `refresh`: every read was used, or the last answer is final. */
  stopped: boolean;
  refresh: () => void;
}

/** Reads `load` until `settled` says its value will not change on its own. `load` and `settled` must be stable. */
export function usePolled<T>(load: () => Promise<T>, settled: (value: T) => boolean): Polled<T> {
  const [round, setRound] = useState(0);
  const [state, setState] = useState<{ value?: T; code?: string; stopped: boolean }>({
    stopped: false,
  });

  useEffect(() => {
    let current = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const read = async (reads: number) => {
      try {
        const value = await load();
        if (!current) return;
        setState({ value, stopped: false });
        if (settled(value)) return;
      } catch (error) {
        if (!current) return;
        const code = error instanceof ApiError ? error.code : "unexpected";
        const stopped = FINAL.has(code);
        setState((before) => ({ ...before, code, stopped }));
        if (stopped) return;
      }
      if (reads >= POLL_LIMIT) {
        setState((before) => ({ ...before, stopped: true }));
        return;
      }
      timer = setTimeout(() => void read(reads + 1), POLL_MS);
    };
    void read(1);
    return () => {
      current = false;
      clearTimeout(timer);
    };
  }, [load, settled, round]);

  const refresh = useCallback(() => {
    setRound((before) => before + 1);
  }, []);
  return { ...state, refresh };
}
