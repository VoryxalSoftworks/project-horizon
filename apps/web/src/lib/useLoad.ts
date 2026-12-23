import { useEffect, useState } from "react";

import { ApiError } from "./apiError";

export type Loaded<T> =
  { kind: "loading" } | { kind: "ready"; value: T } | { kind: "failed"; code: string };

type Settled<T> = { key: string } & (
  { kind: "ready"; value: T } | { kind: "failed"; code: string }
);

/** The result of `load`, run again when `key` changes; an answer that arrives after a newer key is dropped. */
export function useLoad<T>(load: () => Promise<T>, key: string): Loaded<T> {
  const [settled, setSettled] = useState<Settled<T>>();
  useEffect(() => {
    let current = true;
    load().then(
      (value) => {
        if (current) setSettled({ key, kind: "ready", value });
      },
      (error: unknown) => {
        const code = error instanceof ApiError ? error.code : "unexpected";
        if (current) setSettled({ key, kind: "failed", code });
      },
    );
    return () => {
      current = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `key` names everything `load` reads
  }, [key]);
  if (settled === undefined || settled.key !== key) return { kind: "loading" }; // nothing yet for this key
  return settled.kind === "ready"
    ? { kind: "ready", value: settled.value }
    : { kind: "failed", code: settled.code };
}
