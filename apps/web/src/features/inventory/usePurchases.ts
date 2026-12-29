import { useEffect, useRef, useState } from "react";

import { useAccount } from "../../auth/AuthProvider";
import { ApiError } from "../../lib/apiError";
import { usePages, type Pages } from "../../lib/usePages";
import {
  changedIn,
  changeQuantity,
  decide,
  isDecided,
  listSuggestions,
  makeRelease,
  maybeMade,
  MOST,
  type Decision,
  type PurchaseView,
  type ReleaseMade,
  type Suggestion,
} from "./purchases";

/** A suggestion that is not as it was on screen. */
export interface Change {
  before: Suggestion;
  now: Suggestion;
}

/** How the last action ended. */
export type Outcome =
  | { kind: "done"; what: Decision["kind"] | "quantity"; count: number }
  /** `earlier`: a request of a dialog that was closed made it, so it has nothing that was accepted since. */
  | { kind: "released"; release: ReleaseMade; earlier: boolean }
  /** Nothing was written. */
  | { kind: "changed"; changes: Change[] }
  /** Some were deleted: the list was read again. */
  | { kind: "gone" }
  /** Nobody knows whether a release was made, and it was given up: the list was read again. */
  | { kind: "unknown" }
  | { kind: "failed"; code: string };

export interface Purchases {
  pages: Pages<Suggestion>;
  rows: Suggestion[];
  /** Those of `rows` that are ticked, at most `MOST`. */
  chosen: Suggestion[];
  choose: (id: string, chosen: boolean) => void;
  /** All that are shown, up to `MOST`; or none. */
  chooseAll: (chosen: boolean) => void;
  /** Of the last action, until another list is on screen. */
  outcome?: Outcome;
  /** The list that the action was on had left the screen, or was read again, when it ended. */
  away: boolean;
  sending: boolean;
  /** These answer with a problem code when it stays unmade, or when nobody knows; the rest is in `outcome`. */
  onDecide: (decision: Decision, of: Suggestion[]) => Promise<string | undefined>;
  onQuantity: (of: Suggestion, quantity: number) => Promise<string | undefined>;
  onRelease: (of: Suggestion[] | undefined, key: string) => Promise<string | undefined>;
  /** The person is done with the dialog of a release, whether or not it was made. */
  onReleaseClosed: () => void;
  onFailed: (code: string) => void;
  /** Reads the list again from its start. */
  onReadAgain: () => void;
  /** How many times the list was read again. */
  round: number;
}

/** What was done to one reading of a list: the list itself is not read again after each decision, so it keeps its
 * place. */
interface Local {
  key: string;
  now: ReadonlyMap<string, Suggestion>;
  chosen: ReadonlySet<string>;
}

const quantityOf = (of: Suggestion, quantity: number) => `quantity ${of.id} ${String(quantity)}`;

/** A list of suggestions, what is chosen of it, and the actions on it. Nothing that somebody else changed is
 * overwritten: each request names the revisions on screen, and a refusal says what they are now. */
export function usePurchases(view: PurchaseView): Purchases {
  const { state = "proposed", item, location } = view;
  const { me } = useAccount();
  const [round, setRound] = useState(0);
  const shown = JSON.stringify([state, item, location]);
  const key = `${shown} ${String(round)}`;
  /** How many times it was read again for the end of an action on another list: what is chosen here stays. */
  const [renewed, setRenewed] = useState(0);
  const pages = usePages((cursor) => listSuggestions(view, cursor), `${key} ${String(renewed)}`);
  const [kept, setKept] = useState<Local>({ key, now: new Map(), chosen: new Set() });
  const [ended, setEnded] = useState<{ away: boolean; outcome: Outcome }>();
  const [visit, setVisit] = useState({ shown, count: 0 });
  if (visit.shown !== shown) {
    // Another list: how the last action ended was said on the one before.
    setVisit({ shown, count: visit.count + 1 });
    setEnded(undefined);
  }
  const [sending, setSending] = useState(false);
  const lost = useRef<string>(undefined); // the request whose answer never came
  const unanswered = useRef(false); // nobody knows whether the release of the open dialog was made
  /** Of the release of all that nobody has seen made: it names no revision, so only its key tells it from a second. */
  const allKey = useRef<string>(undefined);
  const reading = `${key} ${String(visit.count)}`;
  const current = useRef({ reading, shown });
  useEffect(() => {
    current.current = { reading, shown };
  }, [reading, shown]);
  /** Whether what this render shows is still on screen. */
  const isHere = () => current.current.reading === reading;

  const local =
    kept.key === key
      ? kept
      : { key, now: new Map<string, Suggestion>(), chosen: new Set<string>() };
  const rows = pages.items
    .map((row) => {
      const now = local.now.get(row.id);
      return now !== undefined && now.revision >= row.revision ? now : row;
    })
    .filter((row) => row.state === state);
  const chosen = rows.filter(({ id }) => local.chosen.has(id));

  const readAgain = () => {
    setRound((before) => before + 1);
  };
  /** Says how an action ended where the person is now. The list there is read again, unless nothing can be new. */
  const end = (outcome: Outcome) => {
    const away = !isHere();
    setEnded({ away, outcome });
    if (!away || (outcome.kind === "failed" && !maybeMade(outcome.code))) return;
    if (current.current.shown === shown) {
      readAgain();
      return;
    }
    setRenewed((before) => before + 1);
    // Back on its own list, nothing is chosen: some of it may not be as it was when it was chosen.
    setKept((before) => (before.key === key ? { key, now: new Map(), chosen: new Set() } : before));
  };
  /** Shows suggestions as they are now. Those that left the list make room; when none is left, the next are read. */
  const settle = (found: readonly Suggestion[], unchoose = true) => {
    if (!isHere()) return; // another list is on screen
    const now = new Map(found.map((one) => [one.id, one]));
    setKept((before) => {
      const base = before.key === key ? before : local;
      return {
        key,
        now: new Map([...base.now, ...now]),
        chosen: unchoose ? new Set([...base.chosen].filter((id) => !now.has(id))) : base.chosen,
      };
    });
    const left = rows.some(({ id }) => (now.get(id)?.state ?? state) === state);
    if (!left && (pages.more !== undefined || pages.loadingMore)) readAgain();
  };

  /** Sends a request once at a time, and sorts out a refusal: what changed is shown, and what is gone read again. */
  const send = async (
    name: string,
    of: readonly Suggestion[],
    ask: () => Promise<void>,
    /** Whether what changed is what was asked for: an answer was lost, and the request is sent again. */
    isMade: (now: Suggestion[], sentBefore: boolean) => boolean,
    onMade: (now: Suggestion[]) => void,
  ): Promise<string | undefined> => {
    if (sending) return undefined;
    setSending(true);
    const sentBefore = lost.current === name;
    lost.current = undefined;
    try {
      await ask();
      return undefined;
    } catch (error) {
      const code = error instanceof ApiError ? error.code : "unexpected";
      if (error instanceof ApiError && code === "recommendation_changed") {
        const now = changedIn(error);
        if (now.length === of.length && isMade(now, sentBefore)) {
          onMade(now);
          return undefined;
        }
        settle(now);
        const before = new Map(of.map((one) => [one.id, one]));
        end({
          kind: "changed",
          changes: now.flatMap((one) => {
            const was = before.get(one.id);
            return was === undefined ? [] : [{ before: was, now: one }];
          }),
        });
        return undefined;
      }
      if (code === "recommendation_not_found") {
        if (isHere()) readAgain();
        end({ kind: "gone" });
        return undefined;
      }
      if (maybeMade(code)) lost.current = name;
      return code;
    } finally {
      setSending(false);
    }
  };

  const onDecide: Purchases["onDecide"] = (decision, of) => {
    const made = (now: Suggestion[]) => {
      settle(now);
      end({ kind: "done", what: decision.kind, count: now.length });
    };
    return send(
      JSON.stringify([decision, of.map(({ id }) => id)]),
      of,
      async () => {
        made(await decide(decision, of));
      },
      (now, sentBefore) => now.every((one) => isDecided(one, decision, me.user_id, sentBefore)),
      made,
    );
  };

  const onQuantity: Purchases["onQuantity"] = (of, quantity) => {
    const made = (now: Suggestion[]) => {
      settle(now, false);
      end({ kind: "done", what: "quantity", count: 1 });
    };
    return send(
      quantityOf(of, quantity),
      [of],
      async () => {
        made([await changeQuantity(of, quantity)]);
      },
      (now) => now.every((one) => one.state === "proposed" && one.quantity === quantity),
      made,
    );
  };

  const onRelease: Purchases["onRelease"] = async (of, dialogKey) => {
    const idempotencyKey = of === undefined ? (allKey.current ??= dialogKey) : dialogKey;
    const code = await send(
      idempotencyKey,
      of ?? [],
      async () => {
        const { release, replayed } = await makeRelease(of, idempotencyKey);
        if (of === undefined) allKey.current = undefined;
        if (isHere()) readAgain();
        end({ kind: "released", release, earlier: replayed && idempotencyKey !== dialogKey });
      },
      () => false, // the key makes a repeated request answer with the release
      () => undefined,
    );
    if (code === undefined) unanswered.current = false;
    else if (maybeMade(code)) unanswered.current = true;
    else if (code === "nothing_to_release") {
      // The key made nothing: it would have answered with its release.
      unanswered.current = false;
      allKey.current = undefined;
    }
    return code;
  };

  return {
    pages,
    rows,
    chosen,
    choose: (id, on) => {
      const others = chosen.filter((one) => one.id !== id).map((one) => one.id);
      if (on && others.length >= MOST) return;
      setKept({ ...local, chosen: new Set(on ? [...others, id] : others) });
    },
    chooseAll: (on) => {
      setKept({ ...local, chosen: new Set(on ? rows.slice(0, MOST).map(({ id }) => id) : []) });
    },
    outcome: ended?.outcome,
    away: ended?.away ?? false,
    sending,
    onDecide,
    onQuantity,
    onRelease,
    onReleaseClosed: () => {
      if (!unanswered.current) return;
      unanswered.current = false;
      readAgain();
      end({ kind: "unknown" });
    },
    onFailed: (code) => {
      end({ kind: "failed", code });
    },
    onReadAgain: readAgain,
    round: round + renewed,
  };
}
