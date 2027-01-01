/** How the screens of the suppliers ask the API for something: once at a time, and once for good. */
import { useRef, useState } from "react";
import { ApiError } from "@horizon/web-kit/lib";

import { getCopy, sendCopies } from "./api";

/** The problem code of a failure. */
export const codeOf = (error: unknown): string =>
  error instanceof ApiError ? error.code : "unexpected";

/** No answer came, or none of the API's: it may have been done. */
const isLost = (code: string) => code === "unreachable" || code === "unexpected";

/** The first request with this key is still being done, so the key stays. */
const isBeingDone = (code: string) => code === "idempotency_key_in_use";

/** Makes the request with a key of its own. After an answer that was lost, the same content goes with the same key, so
 * it is done once. */
export function useOnce(): <T>(
  content: unknown,
  request: (key: string) => Promise<T>,
) => Promise<T> {
  const sent = useRef<{ content: string; key: string }>(undefined);
  return async (content, request) => {
    const text = JSON.stringify(content);
    if (sent.current?.content !== text) sent.current = { content: text, key: crypto.randomUUID() };
    try {
      const answer = await request(sent.current.key);
      sent.current = undefined;
      return answer;
    } catch (error) {
      const code = codeOf(error);
      if (!isLost(code) && !isBeingDone(code)) sent.current = undefined;
      throw error;
    }
  };
}

export interface Asking {
  asking: boolean;
  /** Why the last one was refused. */
  code?: string;
  /** Does `work`, unless something is being done. */
  ask: (work: () => Promise<void>) => void;
}

/** For a button with no form: one request at a time. */
export function useAsking(): Asking {
  const [state, setState] = useState<{ asking: boolean; code?: string }>({ asking: false });
  return {
    ...state,
    ask: (work) => {
      if (state.asking) return;
      setState({ asking: true });
      work().then(
        () => {
          setState({ asking: false });
        },
        (error: unknown) => {
          setState({ asking: false, code: codeOf(error) });
        },
      );
    },
  };
}

/** Sends the copies, all or none. When the answer was lost, or says that they were sent before, the copies themselves
 * tell whether `reader` sent them. When they cannot tell either, the code is `maybe_sent`. */
export async function send(ids: readonly string[], reader: string): Promise<void> {
  try {
    await sendCopies([...ids]);
  } catch (error) {
    const code = codeOf(error);
    if (!isLost(code) && code !== "supplier_copy_wrong_state") throw error;
    for (const id of ids) {
      const copy = await getCopy(id).catch(() => undefined);
      if (copy === undefined) throw new ApiError("maybe_sent");
      if (copy.status !== "open" || copy.sent_by !== reader) throw error;
    }
  }
}
