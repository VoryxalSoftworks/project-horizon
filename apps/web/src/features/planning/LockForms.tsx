/** The dialogs of the locks: to lock cells, and to take a lock away. */
import { useLayoutEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";
import { Button } from "@horizon/web-kit/design-system";
import { useFormat } from "@horizon/web-kit/lib";

import type { MessageId } from "../../i18n/locales";
import { ChangedMeanwhile, ReasonDialog, type FormProps } from "./EditForms";
import { EditLines } from "./EditLines";
import type { Cell, Edit } from "./edits";
import type { Target } from "./GridTable";
import { changedOf, lockCells, unlockCells, type Changed } from "./locks";
import { codeOf } from "./patience";

/** Refusals that say something else of a lock, and of an unlock, than of an edit. */
const LOCKING: Record<string, MessageId | undefined> = {
  invalid_adjustment: "planning.lock.nothing",
};
const UNLOCKING: Record<string, MessageId | undefined> = {
  invalid_adjustment: "planning.unlock.gone",
  adjustment_not_found: "planning.unlock.gone",
};

export interface LockDialogProps extends FormProps {
  target: Target;
  cell: Cell;
  /** The edits that the grid's numbers included. */
  seq: number;
  /** Every edit up to this one has ended. */
  settled: number;
  /** The plan's newest edit, whoever made it. */
  newest: number;
  /** The view has filters, or dates that cut the periods. */
  narrowed: boolean;
  demand?: string;
  /** The edits are not followed any more, until `onLook`. */
  stopped: boolean;
  onLook: () => void;
}

/** The words of a refusal that has its own. */
function useOwnWords(own: Record<string, MessageId | undefined>) {
  const intl = useIntl();
  return (code: string) => {
    const id = own[code];
    return id === undefined ? undefined : intl.formatMessage({ id });
  };
}

/** Locks a cell, or a row, at the number that is on screen. Over another number it is asked again (ADR-0018). */
export function LockDialog({
  planId,
  levels,
  target,
  cell,
  seq,
  settled,
  newest,
  narrowed,
  demand,
  stopped,
  onLook,
  onMade,
  onMoved,
  ...dialog
}: LockDialogProps) {
  const intl = useIntl();
  const [openedAt] = useState(newest);
  const explain = useOwnWords(LOCKING);
  const { number } = useFormat();
  /** The number to keep. `seen`: the one before it, when it changed. A lock over another number is another request. */
  const [base, setBase] = useState<{ key: string; seen?: number; now: Changed }>(() => ({
    key: crypto.randomUUID(),
    now: { current: target.shown, seq, adjustments: [] },
  }));
  const warning = useRef<HTMLParagraphElement>(null);
  const changed = base.seen !== undefined;
  useLayoutEffect(() => {
    // What had the focus must not confirm, by a second press of Enter, what nobody read.
    if (changed) warning.current?.focus();
  }, [changed, base]);
  const { current, adjustments } = base.now;
  const waiting = adjustments.some((one) => one.status === "pending" && one.seq > settled);
  const quantity = (value: number) => number(value, { maximumFractionDigits: 2 });
  const facts: [MessageId, string][] = [
    ...(base.seen === undefined
      ? []
      : [["planning.edit.saw", quantity(base.seen)] as [MessageId, string]]),
    [changed ? "planning.edit.before" : "planning.lock.keeps", quantity(current)],
    ["planning.column.series", number(target.series)],
  ];
  return (
    <ReasonDialog
      {...dialog}
      title={intl.formatMessage({ id: "planning.lock.title" })}
      description={intl.formatMessage(
        { id: "planning.lock.about" },
        { row: target.row, period: target.period },
      )}
      action={intl.formatMessage({
        id: changed ? "planning.lock.confirmOver" : "planning.lock.do",
      })}
      ready={!waiting}
      explain={explain}
      onSend={async (reason) => {
        try {
          onMade(await lockCells(planId, cell, base.now.seq, reason, base.key));
          return undefined;
        } catch (error) {
          const code = codeOf(error);
          if (code === "plan_version_wrong_state") onMoved();
          const now = changedOf(error);
          if (now === undefined) return code;
          setBase({ key: crypto.randomUUID(), seen: current, now });
          onLook(); // the edits in between are followed until they end
          return undefined;
        }
      }}
    >
      {demand !== undefined && <p>{demand}</p>}
      {narrowed && <p>{intl.formatMessage({ id: "planning.lock.narrowed" })}</p>}
      <ChangedMeanwhile when={newest > Math.max(openedAt, base.now.seq)} />
      {changed && (
        <p
          ref={warning}
          role="alert"
          tabIndex={-1}
          className="font-medium text-warning focus:outline-none"
        >
          {intl.formatMessage({ id: "planning.lock.stale" })}
        </p>
      )}
      <dl className="grid grid-cols-[1fr_auto] gap-x-4 gap-y-1">
        {facts.map(([id, value]) => (
          <div key={id} className="contents">
            <dt>{intl.formatMessage({ id })}</dt>
            <dd className="text-right font-medium tabular-nums">{value}</dd>
          </div>
        ))}
      </dl>
      {adjustments.length > 0 && (
        <EditLines
          title={intl.formatMessage({ id: "planning.edit.meanwhile" })}
          edits={adjustments}
          levels={levels}
        />
      )}
      <p role="status" className="font-medium empty:sr-only">
        {waiting && intl.formatMessage({ id: "planning.lock.waiting" })}
      </p>
      {waiting && stopped && (
        <Button size="sm" variant="secondary" className="self-start" onClick={onLook}>
          {intl.formatMessage({ id: "planning.edits.look" })}
        </Button>
      )}
    </ReasonDialog>
  );
}

export interface UnlockDialogProps extends FormProps {
  lock: Edit;
}

/** Takes a lock away, whoever made it. */
export function UnlockDialog({
  planId,
  levels,
  lock,
  onMade,
  onMoved,
  ...dialog
}: UnlockDialogProps) {
  const intl = useIntl();
  const explain = useOwnWords(UNLOCKING);
  const [key] = useState(() => crypto.randomUUID());
  return (
    <ReasonDialog
      {...dialog}
      title={intl.formatMessage({ id: "planning.unlock.title" })}
      description={intl.formatMessage({ id: "planning.unlock.about" })}
      action={intl.formatMessage({ id: "planning.unlock.do" })}
      ready
      explain={explain}
      onSend={async (reason) => {
        try {
          onMade(await unlockCells(planId, lock.id, reason, key));
          return undefined;
        } catch (error) {
          const code = codeOf(error);
          if (code === "plan_version_wrong_state") onMoved();
          return code;
        }
      }}
    >
      <EditLines edits={[lock]} levels={levels} />
    </ReasonDialog>
  );
}
