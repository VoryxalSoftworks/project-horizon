import { useEffect, useRef, useState } from "react";

import { ApiError, type Page } from "./apiError";

export interface Pages<T> {
  state: "loading" | "ready" | "failed";
  /** The problem code of the last request, when it failed; the pages already shown stay. */
  code?: string;
  items: T[];
  /** While the first page of a new key loads: what the key before it showed. */
  before?: T[];
  /** Loads the next page, or retries the one that failed; undefined when there is none or one is loading. */
  more?: () => void;
  /** The next page is on its way: `more` comes back, or not, when it is here. */
  loadingMore: boolean;
}

interface Loaded<T> {
  generation: number; // which first load these pages continue: answers for another are dropped
  items: T[];
  next: string | null;
  loading: boolean;
  code?: string;
}

function codeOf(error: unknown): string {
  return error instanceof ApiError ? error.code : "unexpected";
}

/** A paginated list that grows a page at a time. It starts again from the first page when `key` changes; an
 * answer that belongs to an earlier start is dropped, even when `key` comes back to the same value. */
export function usePages<T>(load: (cursor?: string) => Promise<Page<T>>, key: string): Pages<T> {
  const [loaded, setLoaded] = useState<Loaded<T> & { key: string }>();
  const generations = useRef(0);

  useEffect(() => {
    generations.current += 1;
    const generation = generations.current;
    load().then(
      (page) => {
        if (generations.current === generation)
          setLoaded({ key, generation, items: page.items, next: page.next_cursor, loading: false });
      },
      (error: unknown) => {
        if (generations.current === generation)
          setLoaded({
            key,
            generation,
            items: [],
            next: null,
            loading: false,
            code: codeOf(error),
          });
      },
    );
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `key` names everything `load` reads
  }, [key]);

  if (loaded === undefined || loaded.key !== key)
    return { state: "loading", items: [], before: loaded?.items, loadingMore: false };
  if (loaded.code !== undefined && loaded.items.length === 0 && loaded.next === null)
    return { state: "failed", code: loaded.code, items: [], loadingMore: false };
  const { generation, next } = loaded;
  const more =
    next === null || loaded.loading
      ? undefined
      : () => {
          setLoaded((before) => before && { ...before, loading: true, code: undefined });
          const settle = (
            change: (before: Loaded<T> & { key: string }) => Loaded<T> & { key: string },
          ) => {
            setLoaded((before) => (before?.generation === generation ? change(before) : before));
          };
          load(next).then(
            (page) => {
              settle((before) => ({
                ...before,
                items: [...before.items, ...page.items],
                next: page.next_cursor,
                loading: false,
              }));
            },
            (error: unknown) => {
              // `next` stays, so `more` asks for the same page again
              settle((before) => ({ ...before, loading: false, code: codeOf(error) }));
            },
          );
        };
  return {
    state: "ready",
    code: loaded.code,
    items: loaded.items,
    more,
    loadingMore: loaded.loading,
  };
}
