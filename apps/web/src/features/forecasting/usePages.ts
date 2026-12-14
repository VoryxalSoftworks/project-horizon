import { useEffect, useState } from "react";

import { ApiError, type Page } from "./api";

export interface Pages<T> {
  state: "loading" | "ready" | "failed";
  code?: string; // the problem code, when failed
  items: T[];
  /** Loads the next page; undefined when there is none or one is loading. */
  more?: () => void;
}

type Loaded<T> = { key: string; items: T[]; next: string | null; busy: boolean; code?: string };

/** A paginated list that grows a page at a time; it starts again from the first page when `key` changes, and an
 * answer for an older key is dropped. */
export function usePages<T>(load: (cursor?: string) => Promise<Page<T>>, key: string): Pages<T> {
  const [loaded, setLoaded] = useState<Loaded<T>>();
  const [cursor, setCursor] = useState<{ key: string; value: string }>();

  useEffect(() => {
    let current = true;
    const after = cursor?.key === key ? cursor.value : undefined;
    load(after).then(
      (page) => {
        if (!current) return;
        setLoaded((before) => ({
          key,
          items:
            after !== undefined && before?.key === key
              ? [...before.items, ...page.items]
              : page.items,
          next: page.next_cursor,
          busy: false,
        }));
      },
      (error: unknown) => {
        if (!current) return;
        const code = error instanceof ApiError ? error.code : "unexpected";
        setLoaded((before) => ({
          key,
          items: before?.key === key ? before.items : [],
          next: null,
          busy: false,
          code,
        }));
      },
    );
    return () => {
      current = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `key` names everything `load` reads
  }, [key, cursor]);

  if (loaded === undefined || loaded.key !== key) return { state: "loading", items: [] };
  if (loaded.code !== undefined && loaded.items.length === 0)
    return { state: "failed", code: loaded.code, items: [] };
  const next = loaded.next;
  return {
    state: "ready",
    code: loaded.code,
    items: loaded.items,
    more:
      next === null || loaded.busy
        ? undefined
        : () => {
            setLoaded({ ...loaded, busy: true });
            setCursor({ key, value: next });
          },
  };
}
