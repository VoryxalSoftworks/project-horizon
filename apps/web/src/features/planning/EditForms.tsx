/** The dialogs of the edits: to check a new total before it is made, and to take an edit back. */
import { type ReactNode, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";
import { Button, Dialog, TextField } from "@horizon/web-kit/design-system";
import { useFormat } from "@horizon/web-kit/lib";

import type { MessageId } from "../../i18n/locales";
import { EditLines } from "./EditLines";
import {
  lowestOf,
  maybeMade,
  meetsLocks,
  previewTotal,
  setTotal,
  standingOn,
  surprisesOf,
  undoEdit,
  yearOf,
  type Cell,
  type Edit,
  type PlanBucket,
  type Preview,
  type Share,
} from "./edits";
import type { Typed } from "./GridTable";
import { errorMessage } from "./messages";
import { codeOf, patiently } from "./patience";
import { PreviewWarning } from "./PreviewWarning";
import { RuleChoice } from "./RuleChoice";
import type { Levels } from "./view";

/** Why an edit, or an undo, was not made; or that nobody knows whether it was. */
function editError(code: string, sent = false): MessageId {
  if (code === "plan_version_wrong_state") return "planning.edit.notDraft";
  return sent && maybeMade(code) ? "planning.edit.unknown" : errorMessage(code);
}

/** How long a choice waits for the next one before it is previewed: arrow keys go through the ones between. */
const CHOOSING_MS = 300;

export interface FormProps {
  planId: string;
  levels: Levels;
  /** The edit was made: it is on its way. */
  onMade: (edit: Edit) => void;
  onClose: () => void;
  /** Gives the focus back. */
  onReturnFocus: () => void;
  /** The API says that the plan is no draft any more. */
  onMoved: () => void;
}

export interface TotalDialogProps extends FormProps {
  typed: Typed;
  cell: Cell;
  /** The edits that the grid's numbers included when it was typed. */
  seq: number;
  /** Every edit up to this one has ended. */
  settled: number;
  /** The plan's newest edit, whoever made it. */
  newest: number;
  /** The view has filters, or dates that cut the period. */
  narrowed: boolean;
  /** Which demand the numbers are of, where the plan has several. */
  demand?: string;
  /** The edits are not followed any more, until `onLook`. */
  stopped: boolean;
  onLook: () => void;
  /** An edit that the list may not have yet. */
  onSeen: (seq: number) => void;
}

/** What a person read before they confirm: another number since then is shown, never overwritten (ADR-0018). */
interface Base {
  total: number;
  seq: number;
}

type FactName =
  "before" | "after" | "statistical" | `series_${"changed" | "from_zero" | "to_zero" | "at_zero"}`;

type Asked =
  | { kind: "loading"; preparing?: boolean }
  /** An unlock of these cells is being applied: every edit up to `after` had ended when it was asked. */
  | { kind: "unlocking"; after: number }
  | { kind: "failed"; code: string; lowest?: number }
  | { kind: "ready"; preview: Preview; key: string };

/** What a new total does, before it does it. */
export function TotalDialog({
  planId,
  levels,
  typed,
  cell,
  seq,
  settled,
  newest,
  narrowed,
  demand,
  stopped,
  onLook,
  onSeen,
  onMade,
  onMoved,
  ...dialog
}: TotalDialogProps) {
  const intl = useIntl();
  const { number } = useFormat();
  const [base, setBase] = useState<Base>({ total: typed.shown, seq });
  const [asked, setAsked] = useState<Asked>({ kind: "loading" });
  /** What is previewed; a new object asks again. `chosen`: for a choice that a person just made. */
  const [asking, setAsking] = useState<{ share: Share; chosen: boolean }>({
    share: { rule: "proportional" },
    chosen: false,
  });
  const { share } = asking;
  /** What the last preview says of the cell, whatever the rule: it stays while another choice is worked out. */
  const [known, setKnown] = useState<{
    bucket?: PlanBucket;
    series: number;
    locks: boolean;
    others: Edit[];
  }>();
  /** The previews, by key, that were ticked, and that were to be confirmed without the tick. */
  const [ticked, setTicked] = useState<string>();
  const [unticked, setUnticked] = useState<string>();
  const tick = useRef<HTMLInputElement>(null);
  /** The API refused the total for an edit that came after the preview. */
  const [stale, setStale] = useState(false);
  const warning = useRef<HTMLParagraphElement>(null);
  /** The newest edit when the preview came: one after it is not in what is on screen. */
  const [shownAt, setShownAt] = useState(newest);
  const latest = useRef(newest);
  useEffect(() => {
    latest.current = newest;
  });

  const preview = asked.kind === "ready" ? asked.preview : undefined;
  /** An earlier edit of these numbers that still waits: until it ends, no total can be set over it. */
  const waitsFor = Math.max(
    0,
    ...(preview?.others ?? []).filter((one) => one.status === "pending").map((one) => one.seq),
  );
  const waiting = waitsFor > 0;
  const ended = waiting && settled >= waitsFor;
  const ask = (next: Share, chosen: boolean) => {
    setAsked({ kind: "loading" });
    setAsking({ share: next, chosen });
  };
  const again = () => {
    ask(share, false);
  };
  if (ended) again(); // the numbers in the dialog are of before that edit
  if (asked.kind === "unlocking" && settled > asked.after) again();
  const ending = useRef(settled);
  useEffect(() => {
    ending.current = settled;
  });
  const load = useRef({ planId, cell, value: typed.value, onSeen, onMoved });
  useEffect(() => {
    let current = true;
    const { onSeen: seen, onMoved: moved, ...of } = load.current;
    const read = () => {
      const after = ending.current;
      patiently(
        () => previewTotal(of.planId, of.cell, of.value, asking.share),
        () => current,
        () => {
          if (current) setAsked({ kind: "loading", preparing: true });
        },
      ).then(
        (found) => {
          if (!current) return;
          setKnown({
            bucket: found.bucket === "quarter" ? undefined : found.bucket,
            series: found.series,
            locks: meetsLocks(found),
            others: found.others,
          });
          setShownAt(Math.max(latest.current, ...found.others.map((one) => one.seq)));
          // Each preview is a decision of its own; trying again from the same one repeats its key.
          setAsked({ kind: "ready", preview: found, key: crypto.randomUUID() });
          seen(Math.max(found.seq, ...found.others.map((one) => one.seq)));
        },
        (error: unknown) => {
          if (!current) return;
          const code = codeOf(error);
          if (code === "adjustments_pending") {
            setAsked({ kind: "unlocking", after });
            seen(Infinity); // the list may not have the unlock yet, and follows it
            return;
          }
          setAsked({ kind: "failed", code, lowest: lowestOf(error) });
          if (code === "plan_version_wrong_state") moved();
        },
      );
    };
    const timer = setTimeout(read, asking.chosen ? CHOOSING_MS : 0);
    return () => {
      current = false;
      clearTimeout(timer);
    };
  }, [asking]);
  const meanwhile = (known?.others ?? []).filter((one) => one.seq > base.seq);
  const changed = stale || meanwhile.length > 0;
  /** The newest edit that the warning was read for: choosing a rule does not lead away from the choices again. */
  const warned = useRef(0);
  useLayoutEffect(() => {
    if (!changed || preview === undefined) return;
    const newest = Math.max(preview.seq, ...preview.others.map((one) => one.seq));
    if (asking.chosen && newest === warned.current) return;
    warned.current = newest;
    // What had the focus must not confirm, by a second press of Enter, what nobody read.
    warning.current?.focus();
  }, [changed, preview, asking]);
  const surprises = preview === undefined ? [] : surprisesOf(preview, share);
  const key = asked.kind === "ready" ? asked.key : undefined;
  const needsTick = surprises.some(({ serious }) => serious) && ticked !== key;
  const isYear =
    share.periods === undefined ||
    (known?.bucket !== undefined && share.periods === yearOf(known.bucket));
  const alone = known?.series === 1 && share.rule === "proportional";

  const quantity = (value: number) => number(value, { maximumFractionDigits: 2 });
  /** The total was refused when it was confirmed, for being under what the locked cells have by then. */
  const [refusedUnder, setRefusedUnder] = useState<number>();
  const lowestWords = (lowest: number | undefined) =>
    lowest === undefined
      ? undefined
      : intl.formatMessage({ id: "planning.lock.lowest" }, { locked: quantity(lowest) });
  const count = (value: number) => number(value);
  /** While another choice is worked out the names stay, without numbers: the choices do not move under the pointer. */
  const fact = (id: MessageId, name: FactName, write: (value: number) => string) =>
    [intl.formatMessage({ id }), preview === undefined ? "…" : write(preview[name])] as [
      string,
      string,
    ];
  const lockFacts: [string, string][] =
    known?.locks !== true
      ? []
      : (
          [
            ["planning.lock.held", (one) => quantity(one.locked)],
            [
              "planning.lock.others",
              (one) =>
                intl.formatMessage(
                  { id: "planning.lock.fromTo" },
                  {
                    before: quantity(one.before - one.locked),
                    after: quantity(one.after - one.locked),
                  },
                ),
            ],
            ["planning.lock.series", (one) => count(one.series_locked)],
            ["planning.lock.seriesPartly", (one) => count(one.series_partly_locked)],
          ] as [MessageId, (one: Preview) => string][]
        ).map(([id, write]) => [
          intl.formatMessage({ id }),
          preview === undefined ? "…" : write(preview),
        ]);
  const facts: [string, string][] =
    preview === undefined && (known === undefined || asked.kind === "failed")
      ? []
      : [
          ...(changed
            ? [
                [intl.formatMessage({ id: "planning.edit.saw" }), quantity(base.total)] as [
                  string,
                  string,
                ],
              ]
            : []),
          fact("planning.edit.before", "before", quantity),
          fact("planning.edit.after", "after", quantity),
          ...lockFacts,
          fact("planning.edit.statistical", "statistical", quantity),
          fact("planning.edit.changing", "series_changed", count),
          fact("planning.edit.fromZero", "series_from_zero", count),
          fact("planning.edit.toZero", "series_to_zero", count),
          fact("planning.edit.atZero", "series_at_zero", count),
        ];

  return (
    <ReasonDialog
      {...dialog}
      title={intl.formatMessage({ id: "planning.edit.title" })}
      description={intl.formatMessage(
        { id: "planning.edit.cell" },
        { row: typed.row, period: typed.period, value: quantity(typed.value) },
      )}
      action={intl.formatMessage({
        id: changed ? "planning.edit.confirmOver" : "planning.edit.confirm",
      })}
      ready={preview !== undefined && !waiting}
      explain={(code) => (code === "locks_exceed_total" ? lowestWords(refusedUnder) : undefined)}
      onCheck={() => {
        if (!needsTick) return true;
        setUnticked(key);
        tick.current?.focus();
        return false;
      }}
      onSend={async (reason) => {
        if (asked.kind !== "ready") return undefined;
        try {
          const { preview: seen, key: once } = asked;
          onMade(await setTotal(planId, cell, typed.value, share, seen.seq, reason, once));
          return undefined;
        } catch (error) {
          const code = codeOf(error);
          if (code === "plan_version_wrong_state") onMoved();
          setRefusedUnder(lowestOf(error));
          if (code === "adjustments_pending") {
            again(); // it says what is waited for
            return undefined;
          }
          if (code !== "adjustment_stale") return code;
          setBase({ total: asked.preview.before, seq: asked.preview.seq });
          setStale(true);
          again();
          return undefined;
        }
      }}
    >
      {(fixed) => (
        <>
          {demand !== undefined && <p>{demand}</p>}
          {narrowed && <p>{intl.formatMessage({ id: "planning.edit.narrowed" })}</p>}
          {changed && (
            <p
              ref={warning}
              role="alert"
              tabIndex={-1}
              className="font-medium text-warning focus:outline-none"
            >
              {intl.formatMessage({ id: stale ? "planning.edit.stale" : "planning.edit.behind" })}
            </p>
          )}
          <ChangedMeanwhile when={preview !== undefined && newest > shownAt} />
          <RuleChoice
            value={share}
            onChange={(next) => {
              ask(next, true);
            }}
            bucket={known?.bucket}
            same={typed.value === 0 ? "zero" : alone ? "one" : undefined}
            fixed={fixed}
          />
          <div role="status" className="flex flex-col gap-2">
            {facts.length > 0 && (
              <dl className="grid grid-cols-[1fr_auto] gap-x-4 gap-y-1">
                {facts.map(([name, value]) => (
                  <div key={name} className="contents">
                    <dt>{name}</dt>
                    <dd className="text-right font-medium tabular-nums">{value}</dd>
                  </div>
                ))}
              </dl>
            )}
            {asked.kind === "loading" && (
              <p>
                {intl.formatMessage({
                  id:
                    asked.preparing === true ? "planning.edit.preparing" : "planning.edit.checking",
                })}
              </p>
            )}
            {preview !== undefined &&
              (share.rule !== "proportional" || preview.basis === "consensus") && (
                <p className="text-fg-muted">
                  {intl.formatMessage({ id: `planning.edit.by.${share.rule}` })}
                </p>
              )}
            {known?.locks === true && (
              <p className="text-fg-muted">{intl.formatMessage({ id: "planning.lock.carry" })}</p>
            )}
            {waiting && (
              <p className="font-medium">{intl.formatMessage({ id: "planning.edit.waiting" })}</p>
            )}
            {asked.kind === "unlocking" && (
              <p className="font-medium">{intl.formatMessage({ id: "planning.lock.unlocking" })}</p>
            )}
          </div>
          {meanwhile.length > 0 && (
            <EditLines
              title={intl.formatMessage({ id: "planning.edit.meanwhile" })}
              edits={meanwhile}
              levels={levels}
            />
          )}
          {(waiting || asked.kind === "unlocking") && stopped && (
            <Button size="sm" variant="secondary" className="self-start" onClick={onLook}>
              {intl.formatMessage({ id: "planning.edits.look" })}
            </Button>
          )}
          {asked.kind === "failed" && (
            <div className="flex flex-wrap items-center gap-3">
              <p role="alert" className="font-medium text-danger">
                {lowestWords(asked.lowest) ??
                  intl.formatMessage({
                    id:
                      share.rule !== "reference" || asked.code !== "nothing_to_spread"
                        ? editError(asked.code)
                        : isYear
                          ? "planning.edit.nothingSoldInYear"
                          : "planning.edit.nothingSold",
                  })}
              </p>
              <Button size="sm" variant="secondary" onClick={again}>
                {intl.formatMessage({ id: "common.retry" })}
              </Button>
            </div>
          )}
          {surprises.length > 0 && (
            <PreviewWarning
              key={key}
              ref={tick}
              surprises={surprises}
              aroundLocks={known?.locks === true}
              ticked={ticked === key}
              onTick={(on) => {
                if (fixed) return;
                setTicked(on ? key : undefined);
                setUnticked(undefined);
              }}
              missing={unticked === key}
            />
          )}
        </>
      )}
    </ReasonDialog>
  );
}

export interface UndoDialogProps extends FormProps {
  edit: Edit;
}

/** Takes an edit back, while nothing stands on it. */
export function UndoDialog({ planId, levels, edit, onMade, onMoved, ...dialog }: UndoDialogProps) {
  const intl = useIntl();
  const [key] = useState(() => crypto.randomUUID());
  const [above, setAbove] = useState<Edit[]>([]);
  return (
    <ReasonDialog
      {...dialog}
      title={intl.formatMessage({ id: "planning.undo.title" })}
      description={intl.formatMessage({ id: "planning.undo.about" }, { seq: edit.seq })}
      action={intl.formatMessage({ id: "planning.undo.confirm" })}
      ready
      onSend={async (reason) => {
        setAbove([]);
        try {
          onMade(await undoEdit(planId, edit.id, reason, key));
          return undefined;
        } catch (error) {
          const code = codeOf(error);
          if (code === "plan_version_wrong_state") onMoved();
          setAbove(standingOn(error));
          return code;
        }
      }}
    >
      <EditLines edits={[edit]} levels={levels} />
      {above.length > 0 && (
        <EditLines
          title={intl.formatMessage({ id: "planning.undo.above" })}
          edits={above}
          levels={levels}
        />
      )}
    </ReasonDialog>
  );
}

export interface ReasonDialogProps extends Pick<FormProps, "onClose" | "onReturnFocus"> {
  title: string;
  description: string;
  action: string;
  /** What is to be confirmed is on screen. */
  ready: boolean;
  /** Whether all but the reason is given; if not, it shows what is missing. */
  onCheck?: () => boolean;
  /** Sends it. Answers with a problem code when it was refused, or when nobody knows whether it was made. */
  onSend: (reason: string) => Promise<string | undefined>;
  /** The words for a code that says something else here than of an edit. */
  explain?: (code: string) => string | undefined;
  /** `fixed`: what is confirmed cannot change, for it is being sent or may have been. */
  children: ReactNode | ((fixed: boolean) => ReactNode);
}

/** That somebody edited the plan while a dialog is open. What it confirms stays what the person saw, so the API refuses it
 * when these are the numbers that changed. In the page from the start, for screen readers. */
export function ChangedMeanwhile({ when }: { when: boolean }) {
  const intl = useIntl();
  return (
    <p role="status" className="text-sm empty:sr-only">
      {when && intl.formatMessage({ id: "planning.live.meanwhile" })}
    </p>
  );
}

/** A dialog that asks why, and sends once at a time. */
export function ReasonDialog({
  title,
  description,
  action,
  ready,
  onCheck = () => true,
  onSend,
  explain,
  onClose,
  onReturnFocus,
  children,
}: ReasonDialogProps) {
  const intl = useIntl();
  const [reason, setReason] = useState("");
  const [missing, setMissing] = useState(false);
  const [sending, setSending] = useState(false);
  const [code, setCode] = useState<string>();
  /** A request with this reason may have been made: the same one, sent again, makes it once. */
  const [locked, setLocked] = useState(false);
  const field = useRef<HTMLInputElement>(null);
  /** The first answer was lost, and the plan was moved since: only the list says whether it was made. */
  const gone = locked && code === "plan_version_wrong_state";
  const canSend = ready && !sending;
  return (
    <Dialog
      open
      title={title}
      description={description}
      closeLabel={intl.formatMessage({ id: "common.close" })}
      initialFocus={field}
      onReturnFocus={onReturnFocus}
      onOpenChange={() => {
        if (!sending) onClose();
      }}
    >
      <form
        noValidate
        aria-label={title}
        className="flex flex-col gap-4"
        onSubmit={(event) => {
          event.preventDefault();
          if (!canSend) return;
          const noReason = reason.trim() === "";
          setMissing(noReason);
          if (!onCheck()) return;
          if (noReason) {
            field.current?.focus();
            return;
          }
          setSending(true);
          setCode(undefined);
          void onSend(reason.trim())
            .then((refused) => {
              setCode(refused);
              setLocked((before) => refused !== undefined && (before || maybeMade(refused)));
            })
            .finally(() => {
              setSending(false);
            });
        }}
      >
        {typeof children === "function" ? children(sending || locked) : children}
        <TextField
          ref={field}
          label={intl.formatMessage({ id: "planning.edit.reason" })}
          error={missing ? intl.formatMessage({ id: "planning.edit.reasonMissing" }) : undefined}
          maxLength={500}
          autoComplete="off"
          value={reason}
          readOnly={sending || locked}
          onChange={(event) => {
            setReason(event.target.value);
            setMissing(false);
          }}
        />
        {code !== undefined && (
          <p role="alert" className="font-medium text-danger">
            {(gone ? undefined : explain?.(code)) ??
              intl.formatMessage({
                id: gone ? "planning.edit.gone" : editError(code, true),
              })}
          </p>
        )}
        <div className="flex flex-wrap gap-3">
          <Button type="submit" aria-disabled={!canSend}>
            {action}
          </Button>
          <Button variant="secondary" disabled={sending} onClick={onClose}>
            {intl.formatMessage({ id: "common.close" })}
          </Button>
        </div>
      </form>
    </Dialog>
  );
}
