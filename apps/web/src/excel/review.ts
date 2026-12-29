/** Sending what was changed in a sheet: each cell is an edit of its own, previewed first and followed until it ended.
 * One that is refused does not stop the others. */
import {
  listEdits,
  lowestOf,
  maybeMade,
  previewTotal,
  setTotal,
  surprisesOf,
  type Edit,
  type Preview,
  type Share,
  type Surprise,
} from "../features/planning/edits";
import { codeOf, patiently } from "../features/planning/patience";
import type { Change } from "./changes";
import type { Seen } from "./snapshot";

export const MAX_CHANGES = 50;
export const LOOK_MS = 1000;
/** After this the edits are looked at only when asked. */
export const LOOK_LIMIT = 300;
const AT_ONCE = 2;
/** The sheet has totals: how one is shared is chosen in the web app. */
const SHARE: Share = { rule: "proportional" };

export type State =
  | { kind: "checking"; preparing?: boolean }
  /** An earlier edit of the same numbers is being applied: every edit up to `until` has to end. */
  | { kind: "waiting"; until: number }
  | { kind: "refused"; code: string; lowest?: number }
  | {
      kind: "ready";
      preview: Preview;
      /** Each preview is a decision of its own; trying again from the same one repeats its key. */
      key: string;
      surprises: Surprise[];
      /** Edits that the person has not seen in the sheet. */
      meanwhile: Edit[];
      /** The number is another than the one in the sheet: it is sent only after a tick. */
      conflict: boolean;
      agreed: boolean;
      warned: boolean;
    }
  | { kind: "sending" }
  /** The answer was lost. Sent again with the same key and reason, it is made once. */
  | { kind: "unknown"; key: string; reason: string; baseSeq: number }
  | { kind: "applying"; edit: Edit }
  | { kind: "applied"; edit: Edit }
  | { kind: "failed"; edit: Edit };

export interface Line {
  change: Change;
  seen: Seen;
  state: State;
}

/** Whether nothing more is asked of the person before the cell is sent. */
export const canSend = ({ state }: Line): boolean => state.kind === "unknown" || isReady(state);

export function isReady(state: State): boolean {
  return (
    state.kind === "ready" &&
    (state.agreed || !state.conflict) &&
    (state.warned || !state.surprises.some(({ serious }) => serious))
  );
}

export class Review {
  #lines: readonly Line[];
  readonly #planId: string;
  readonly #listeners = new Set<() => void>();
  #closed = false;
  #looking = false;
  #stopped = false;

  constructor(planId: string, changes: readonly Change[]) {
    this.#planId = planId;
    this.#lines = changes.map((change) => ({
      change,
      seen: change.seen,
      state: { kind: "checking" },
    }));
  }

  readonly subscribe = (listener: () => void): (() => void) => {
    this.#listeners.add(listener);
    return () => {
      this.#listeners.delete(listener);
    };
  };
  readonly lines = (): readonly Line[] => this.#lines;
  /** The edits are not looked at any more, until `look`. */
  readonly stopped = (): boolean => this.#stopped;

  /** Leaving now would drop cells that were to be sent, or the key that makes sending one again safe. */
  readonly isSending = (): boolean =>
    this.#lines.some(
      ({ state: { kind } }) =>
        kind === "sending" || kind === "unknown" || (kind === "applying" && !this.#stopped),
    );

  close(): void {
    this.#closed = true;
  }

  async start(): Promise<void> {
    await this.#preview(this.#lines.map(({ change }) => change.key));
  }

  /** The person read what is said of a cell. `what`: the conflict, or the warnings. */
  tick(key: string, what: "agreed" | "warned", on: boolean): void {
    const state = this.#line(key)?.state;
    if (state?.kind === "ready") this.#set(key, { state: { ...state, [what]: on } });
  }

  /** Previews a refused cell again. */
  again(key: string): Promise<void> {
    return this.#preview([key]);
  }

  /** Sends every cell that can be. */
  async send(reason: string): Promise<void> {
    const keys = this.#lines.filter(canSend).map(({ change }) => change.key);
    // Taken at once, so that a second press sends nothing twice.
    const taken = keys.flatMap((key) => {
      const line = this.#line(key);
      if (line === undefined) return [];
      const { state } = line;
      const sending =
        state.kind === "ready"
          ? { key: state.key, reason, baseSeq: state.preview.seq, before: state.preview.before }
          : state.kind === "unknown"
            ? { key: state.key, reason: state.reason, baseSeq: state.baseSeq }
            : undefined;
      if (sending === undefined) return [];
      this.#set(key, { state: { kind: "sending" } });
      return [{ line, sending }];
    });
    const stale: string[] = [];
    const waiting: string[] = [];
    await inPairs(taken, async ({ line: { change }, sending }) => {
      if (this.#closed) return;
      const { key } = change;
      try {
        const edit = await patiently(
          () =>
            setTotal(
              this.#planId,
              change.cell,
              change.value,
              SHARE,
              sending.baseSeq,
              sending.reason,
              sending.key,
            ),
          () => !this.#closed,
        );
        this.#set(key, { state: ended(edit) });
      } catch (error) {
        const code = codeOf(error);
        if (code === "adjustments_pending") waiting.push(key);
        else if (code === "adjustment_stale") {
          const line = this.#line(key);
          // From here, what is new is what came after the preview; the preview says what it is.
          if (line !== undefined)
            this.#set(key, {
              seen: { number: sending.before ?? line.seen.number, seq: sending.baseSeq },
            });
          stale.push(key);
        } else if (maybeMade(code))
          this.#set(key, {
            state: {
              kind: "unknown",
              key: sending.key,
              reason: sending.reason,
              baseSeq: sending.baseSeq,
            },
          });
        else this.#set(key, { state: { kind: "refused", code, lowest: lowestOf(error) } });
      }
    });
    void this.look();
    await Promise.all([this.#preview(stale, true), this.#preview(waiting)]);
  }

  /** Reads the plan's edits until those that are waited for have ended. */
  async look(): Promise<void> {
    if (this.#looking) return;
    this.#looking = true;
    this.#stopped = false;
    try {
      for (let times = 0; this.#wanted() !== undefined; times += 1) {
        if (times >= LOOK_LIMIT) {
          this.#stopped = true;
          this.#tell();
          return;
        }
        await new Promise((resolve) => setTimeout(resolve, LOOK_MS));
        if (this.#closed) return;
        const wanted = this.#wanted();
        if (wanted === undefined) return;
        const edits = await this.#edits(wanted).catch(() => undefined); // it is read again
        if (edits !== undefined) await this.#heard(edits);
      }
    } finally {
      this.#looking = false;
    }
  }

  /** The oldest edit that something waits for; undefined when nothing does. */
  #wanted(): number | undefined {
    const seqs = this.#lines.flatMap(({ state }) =>
      state.kind === "applying" ? [state.edit.seq] : state.kind === "waiting" ? [state.until] : [],
    );
    return seqs.length === 0 || this.#closed ? undefined : Math.min(...seqs);
  }

  /** The newest edits, back to the one wanted. */
  async #edits(wanted: number): Promise<Edit[]> {
    const edits: Edit[] = [];
    let cursor: string | undefined;
    do {
      const page = await listEdits(this.#planId, cursor);
      edits.push(...page.items);
      cursor = page.next_cursor ?? undefined;
    } while (cursor !== undefined && (edits.at(-1)?.seq ?? 0) > wanted);
    return edits;
  }

  async #heard(edits: readonly Edit[]): Promise<void> {
    const pending = edits.filter(({ status }) => status === "pending").map(({ seq }) => seq);
    const free: string[] = [];
    for (const { change, state } of this.#lines) {
      if (state.kind === "applying") {
        const now = edits.find(({ id }) => id === state.edit.id);
        if (now !== undefined && now.status !== "pending")
          this.#set(change.key, { state: ended(now) });
      } else if (state.kind === "waiting" && !pending.some((seq) => seq <= state.until))
        free.push(change.key);
    }
    await this.#preview(free);
  }

  async #preview(keys: readonly string[], stale = false): Promise<void> {
    for (const key of keys) this.#set(key, { state: { kind: "checking" } });
    await inPairs(keys, async (key) => {
      const line = this.#line(key);
      if (line === undefined || this.#closed) return;
      const { change, seen } = line;
      try {
        const preview = await patiently(
          () => previewTotal(this.#planId, change.cell, change.value, SHARE),
          () => !this.#closed,
          () => {
            this.#set(key, { state: { kind: "checking", preparing: true } });
          },
        );
        const waits = preview.others.filter(({ status }) => status === "pending");
        const meanwhile = preview.others.filter(({ seq }) => seq > seen.seq);
        this.#set(key, {
          state:
            waits.length > 0
              ? { kind: "waiting", until: Math.max(...waits.map(({ seq }) => seq)) }
              : {
                  kind: "ready",
                  preview,
                  key: crypto.randomUUID(),
                  surprises: surprisesOf(preview, SHARE),
                  meanwhile,
                  conflict: stale || meanwhile.length > 0,
                  agreed: false,
                  warned: false,
                },
        });
      } catch (error) {
        const code = codeOf(error);
        this.#set(key, {
          state:
            code === "adjustments_pending" // an unlock of these cells
              ? { kind: "waiting", until: Infinity }
              : { kind: "refused", code, lowest: lowestOf(error) },
        });
      }
    });
    void this.look();
  }

  #line(key: string): Line | undefined {
    return this.#lines.find(({ change }) => change.key === key);
  }

  #set(key: string, now: Partial<Pick<Line, "seen" | "state">>): void {
    if (this.#closed) return;
    this.#lines = this.#lines.map((line) => (line.change.key === key ? { ...line, ...now } : line));
    this.#tell();
  }

  #tell(): void {
    for (const listener of this.#listeners) listener();
  }
}

function ended(edit: Edit): State {
  if (edit.status === "applied") return { kind: "applied", edit };
  return { kind: edit.status === "failed" ? "failed" : "applying", edit };
}

async function inPairs<T>(all: readonly T[], work: (one: T) => Promise<void>): Promise<void> {
  const left = [...all];
  const next = async () => {
    for (let one = left.shift(); one !== undefined; one = left.shift()) await work(one);
  };
  await Promise.all(Array.from({ length: AT_ONCE }, next));
}
