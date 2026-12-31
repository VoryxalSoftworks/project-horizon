import { useState } from "react";

import { ApiError } from "../../lib/apiError";
import { useLoad, type Loaded } from "../../lib/useLoad";
import { readAutomatic, saveAutomatic } from "./purchases";

/** How the last change ended. */
export type AutomaticOutcome =
  | { kind: "changed"; automatic: boolean }
  /** The API refused it, or its answer never came: what is saved was read again. */
  | { kind: "failed"; code: string };

const codeOf = (error: unknown) => (error instanceof ApiError ? error.code : "unexpected");

/** Whether purchase calculations start by themselves, and the change of it. What is shown is what was last read or
 * saved: after a change that failed, it is read again rather than guessed. */
export function useAutomatic() {
  const [round, setRound] = useState(0);
  const first = useLoad(readAutomatic, String(round));
  const [later, setLater] = useState<Loaded<boolean>>();
  const [outcome, setOutcome] = useState<AutomaticOutcome>();
  const [sending, setSending] = useState(false);

  const readSaved = async (): Promise<Loaded<boolean>> => {
    try {
      return { kind: "ready", value: await readAutomatic() };
    } catch (error) {
      return { kind: "failed", code: codeOf(error) };
    }
  };
  const onTurn = async (automatic: boolean) => {
    if (sending) return; // one request at a time
    setSending(true);
    setOutcome(undefined);
    try {
      const saved = await saveAutomatic(automatic);
      setLater({ kind: "ready", value: saved });
      setOutcome({ kind: "changed", automatic: saved });
    } catch (error) {
      setLater(await readSaved());
      setOutcome({ kind: "failed", code: codeOf(error) });
    } finally {
      setSending(false);
    }
  };
  const onReadAgain = () => {
    setLater(undefined);
    setOutcome(undefined);
    setRound((before) => before + 1);
  };

  return { setting: later ?? first, outcome, sending, onTurn, onReadAgain };
}
