/** The dialogs of the edits: to check a new total before it is made, and to take an edit back. */
import { useEffect, useRef, useState, type ReactNode } from "react";
import { useIntl } from "react-intl";

import { Button, Dialog, TextField } from "../../design-system";
import type { MessageId } from "../../i18n/locales";
import { ApiError } from "../../lib/apiError";
import { useFormat } from "../../lib/format";
import { EditLines } from "./EditLines";
import {
  maybeMade,
  previewTotal,
  setTotal,
  standingOn,
  undoEdit,
  type Cell,
  type Edit,
  type Preview,
} from "./edits";
import type { Typed } from "./GridTable";
import { errorMessage } from "./messages";
import type { Levels } from "./view";

/** Why an edit, or an undo, was not made; or that nobody knows whether it was. */
function editError(code: string, sent = false): MessageId {
  if (code === "plan_version_wrong_state") return "planning.edit.notDraft";
  return sent && maybeMade(code) ? "planning.edit.unknown" : errorMessage(code);
}

const codeOf = (error: unknown) => (error instanceof ApiError ? error.code : "unexpected");

interface FormProps {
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

type Asked =
  | { kind: "loading" }
  | { kind: "failed"; code: string }
  | { kind: "ready"; preview: Preview; key: string };

/** What a new total does, before it does it. */
export function TotalDialog({
  planId,
  levels,
  typed,
  cell,
  seq,
  settled,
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
  const [attempt, setAttempt] = useState(0);
  /** The API refused the total for an edit that came after the preview. */
  const [stale, setStale] = useState(false);
  const warning = useRef<HTMLParagraphElement>(null);

  const preview = asked.kind === "ready" ? asked.preview : undefined;
  /** An earlier edit of these numbers that still waits: until it ends, no total can be set over it. */
  const waitsFor = Math.max(
    0,
    ...(preview?.others ?? []).filter((one) => one.status === "pending").map((one) => one.seq),
  );
  const waiting = waitsFor > 0;
  const ended = waiting && settled >= waitsFor;
  const again = () => {
    setAsked({ kind: "loading" });
    setAttempt((before) => before + 1);
  };
  if (ended) again(); // the numbers in the dialog are of before that edit
  const load = useRef({ planId, cell, value: typed.value, onSeen, onMoved });
  useEffect(() => {
    let current = true;
    const { onSeen: seen, onMoved: moved, ...ask } = load.current;
    previewTotal(ask.planId, ask.cell, ask.value).then(
      (found) => {
        if (!current) return;
        // Each preview is a decision of its own; trying again from the same one repeats its key.
        setAsked({ kind: "ready", preview: found, key: crypto.randomUUID() });
        seen(Math.max(found.seq, ...found.others.map((one) => one.seq)));
      },
      (error: unknown) => {
        if (!current) return;
        const code = codeOf(error);
        setAsked({ kind: "failed", code });
        if (code === "plan_version_wrong_state") moved();
      },
    );
    return () => {
      current = false;
    };
  }, [attempt]);
  const meanwhile = (preview?.others ?? []).filter((one) => one.seq > base.seq);
  const changed = stale || meanwhile.length > 0;
  useEffect(() => {
    // What had the focus must not confirm, by a second press of Enter, what nobody read.
    if (changed && preview !== undefined) warning.current?.focus();
  }, [changed, preview]);

  const quantity = (value: number) => number(value, { maximumFractionDigits: 2 });
  const facts: [string, string][] =
    preview === undefined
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
          [intl.formatMessage({ id: "planning.edit.before" }), quantity(preview.before)],
          [intl.formatMessage({ id: "planning.edit.after" }), quantity(preview.after)],
          [intl.formatMessage({ id: "planning.edit.statistical" }), quantity(preview.statistical)],
          [intl.formatMessage({ id: "planning.edit.changing" }), number(preview.series_changed)],
          [intl.formatMessage({ id: "planning.edit.atZero" }), number(preview.series_at_zero)],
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
      onSend={async (reason) => {
        if (asked.kind !== "ready") return undefined;
        try {
          const { preview: seen, key } = asked;
          onMade(await setTotal(planId, cell, typed.value, seen.seq, reason, key));
          return undefined;
        } catch (error) {
          const code = codeOf(error);
          if (code === "plan_version_wrong_state") onMoved();
          if (code !== "adjustment_stale") return code;
          setBase({ total: asked.preview.before, seq: asked.preview.seq });
          setStale(true);
          again();
          return undefined;
        }
      }}
    >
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
      <div role="status" className="flex flex-col gap-2">
        {asked.kind === "loading" && <p>{intl.formatMessage({ id: "planning.edit.checking" })}</p>}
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
        {preview !== undefined && (
          <p className="text-fg-muted">
            {intl.formatMessage({ id: `planning.edit.basis.${preview.basis}` })}
          </p>
        )}
        {waiting && (
          <p className="font-medium">{intl.formatMessage({ id: "planning.edit.waiting" })}</p>
        )}
      </div>
      {meanwhile.length > 0 && (
        <EditLines
          title={intl.formatMessage({ id: "planning.edit.meanwhile" })}
          edits={meanwhile}
          levels={levels}
        />
      )}
      {waiting && stopped && (
        <Button size="sm" variant="secondary" className="self-start" onClick={onLook}>
          {intl.formatMessage({ id: "planning.edits.look" })}
        </Button>
      )}
      {asked.kind === "failed" && (
        <div className="flex flex-wrap items-center gap-3">
          <p role="alert" className="font-medium text-danger">
            {intl.formatMessage({ id: editError(asked.code) })}
          </p>
          <Button size="sm" variant="secondary" onClick={again}>
            {intl.formatMessage({ id: "common.retry" })}
          </Button>
        </div>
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

interface ReasonDialogProps extends Pick<FormProps, "onClose" | "onReturnFocus"> {
  title: string;
  description: string;
  action: string;
  /** What is to be confirmed is on screen. */
  ready: boolean;
  /** Sends it. Answers with a problem code when it was refused, or when nobody knows whether it was made. */
  onSend: (reason: string) => Promise<string | undefined>;
  children: ReactNode;
}

/** A dialog that asks why, and sends once at a time. */
function ReasonDialog({
  title,
  description,
  action,
  ready,
  onSend,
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
          if (reason.trim() === "") {
            setMissing(true);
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
        {children}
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
            {intl.formatMessage({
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
