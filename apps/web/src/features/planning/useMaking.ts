import { useEffect, useRef, useState } from "react";
import { ApiError } from "@horizon/web-kit/lib";

import type { Plan } from "./api";

/** The run is not its scope's published one any more. */
export const REPLACED = new Set(["run_not_published", "run_not_found"]);

export interface Making {
  /** Why the last plan asked for was refused. */
  code?: string;
  /** How many were. */
  failures: number;
  clear: () => void;
  /** Asks for the plan that `content` names, and gives the refusal's code when there is none. */
  make: (
    content: (string | undefined)[],
    send: (key: string) => Promise<Plan>,
  ) => Promise<string | undefined>;
}

/** Makes a plan. `onSending`: while it is on its way, which closing would not stop. */
export function useMaking(
  onMade: (plan: Plan) => void,
  onSending: (sending: boolean) => void,
): Making {
  const [code, setCode] = useState<string>();
  const [failures, setFailures] = useState(0);
  // One key for each plan asked for: sent again after an answer that was lost, it makes no second one.
  const keys = useRef(new Map<string, string>());
  const here = useRef(false);
  useEffect(() => {
    here.current = true;
    return () => {
      here.current = false;
    };
  }, []);
  return {
    code,
    failures,
    clear: () => {
      setCode(undefined);
    },
    make: async (content, send) => {
      const name = JSON.stringify(content);
      const key = keys.current.get(name) ?? crypto.randomUUID();
      keys.current.set(name, key);
      onSending(true);
      try {
        const plan = await send(key);
        if (here.current) onMade(plan); // not when the person went to another page meanwhile
        return undefined;
      } catch (error) {
        const refused = error instanceof ApiError ? error.code : "unexpected";
        setCode(refused);
        setFailures((before) => before + 1);
        return refused;
      } finally {
        onSending(false);
      }
    },
  };
}
