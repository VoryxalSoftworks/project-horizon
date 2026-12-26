import { useCallback, useEffect, useRef, useState } from "react";

import { countUnread } from "./api";

/** How often the count is read while the page is visible and in use. */
export const EVERY_MS = 60_000;
/** After this long without a sign of the user nothing is read: each read could renew the token, and an idle user's
 * session must go idle. */
export const AWAY_MS = 5 * 60_000;

const SIGNS = ["pointerdown", "pointermove", "wheel", "keydown"] as const;

export interface UnreadCount {
  /** Undefined until it is known. A read that fails keeps the last one. */
  unread?: number;
  /** Reads it now. */
  refresh: () => void;
}

/** How many of the user's notifications are unread, kept up to date. */
export function useUnreadCount(): UnreadCount {
  const [unread, setUnread] = useState<number>();
  const readNow = useRef<() => void>(undefined);

  useEffect(() => {
    let current = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let reads = 0;
    let readAt = -Infinity;
    let seenAt = Date.now();

    const read = () => {
      clearTimeout(timer);
      timer = setTimeout(turn, EVERY_MS);
      readAt = Date.now();
      reads += 1;
      const mine = reads;
      countUnread().then(
        (count) => {
          if (current && mine === reads) setUnread(count); // not an answer that a later read overtook
        },
        () => undefined, // the next turn tries again
      );
    };
    /** Reads when it is time, or waits until then; stops while nobody looks. */
    const turn = () => {
      clearTimeout(timer);
      timer = undefined;
      const now = Date.now();
      if (document.hidden || now - seenAt >= AWAY_MS) return;
      const wait = Math.min(EVERY_MS, readAt + EVERY_MS - now); // the clock may be set back
      if (wait <= 0) read();
      else timer = setTimeout(turn, wait);
    };
    const seen = () => {
      if (document.hidden) return;
      seenAt = Date.now();
      if (timer === undefined) turn();
    };

    readNow.current = read;
    turn();
    document.addEventListener("visibilitychange", seen);
    for (const sign of SIGNS) window.addEventListener(sign, seen, { passive: true });
    return () => {
      current = false;
      readNow.current = undefined;
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", seen);
      for (const sign of SIGNS) window.removeEventListener(sign, seen);
    };
  }, []);

  const refresh = useCallback(() => {
    readNow.current?.();
  }, []);
  return { unread, refresh };
}
