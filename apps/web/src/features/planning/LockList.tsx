import { type Ref, useEffect, useImperativeHandle, useLayoutEffect, useRef } from "react";
import { useIntl } from "react-intl";
import { Badge, Button, Card, focusRing } from "@horizon/web-kit/design-system";
import { Failure } from "@horizon/web-kit/lib";

import type { Edit } from "./edits";
import { useEditWords } from "./EditLines";
import { errorMessage } from "./messages";
import type { CellAsked, CellLocks } from "./useCellLocks";
import type { Levels } from "./view";

export interface LockListProps {
  ref: Ref<HTMLElement>;
  /** All those of the plan. */
  locks: Edit[];
  levels: Levels;
  /** The cell that its locks were asked for from, which has the focus come here, and what is known of them. */
  of?: CellAsked;
  held?: CellLocks;
  /** Back to all the locks. */
  onAll: () => void;
  /** Takes a lock away. Without it, the list is only read. */
  onUnlock?: (lock: Edit, button: HTMLElement) => void;
  /** The list had the focus, and is gone. */
  onGone: () => void;
}

/** The locks in force, the newest first: all of them, or those alone that hold a cell. */
export function LockList({ ref, locks, levels, of, held, onAll, onUnlock, onGone }: LockListProps) {
  const intl = useIntl();
  const words = useEditWords(levels);
  const card = useRef<HTMLElement>(null);
  useImperativeHandle(ref, () => card.current as HTMLElement);
  /** The focus is in here: a button that goes away with its lock does not say that it left. */
  const has = useRef(false);
  useLayoutEffect(() => {
    if (has.current && card.current?.contains(document.activeElement) === false)
      card.current.focus();
  });
  useLayoutEffect(() => {
    if (of !== undefined) card.current?.focus();
  }, [of]);
  const gone = useRef(onGone);
  useEffect(() => {
    gone.current = onGone;
  });
  useEffect(
    () => () => {
      if (has.current) gone.current();
    },
    [],
  );
  const shown = held === undefined || held.isUnread ? locks : held.items;
  /** What is said of the cell. While its locks are read again, those of before stay. */
  let said: "reading" | "held" | "none" | "failed" | undefined;
  if (held?.state === "failed") said = "failed";
  else if (held !== undefined && held.items.length > 0) said = "held";
  else if (held !== undefined) said = held.state === "known" ? "none" : "reading";
  return (
    <Card
      ref={card}
      tabIndex={-1}
      className={focusRing}
      title={intl.formatMessage({ id: "planning.locks.title" })}
      onFocus={() => {
        has.current = true;
      }}
      onBlur={() => {
        has.current = false;
      }}
    >
      <p role="status" className="mb-2 font-medium empty:sr-only">
        {of !== undefined &&
          said !== undefined &&
          intl.formatMessage(
            { id: `planning.locks.${said}` },
            { row: of.row, period: of.period, count: shown.length },
          )}
      </p>
      {held?.code !== undefined && (
        <Failure code={held.code} message={errorMessage} onRetry={held.retry} />
      )}
      {held !== undefined && (
        <Button size="sm" variant="secondary" onClick={onAll}>
          {intl.formatMessage({ id: locks.length > 0 ? "planning.locks.all" : "common.close" })}
        </Button>
      )}
      <ul className="flex flex-col">
        {shown.map((lock) => (
          <li
            key={lock.id}
            className="flex flex-wrap items-start justify-between gap-3 border-t border-line-subtle py-2"
          >
            <div className="min-w-0 break-words">
              <p className="font-medium">
                {words.numbers(lock)}{" "}
                {lock.status === "pending" && (
                  <Badge tone="warning">
                    {intl.formatMessage({ id: "planning.edits.pending" })}
                  </Badge>
                )}
              </p>
              <p>{lock.reason}</p>
              <p className="text-fg-muted">
                {intl.formatMessage(
                  { id: "planning.locks.by" },
                  { seq: lock.seq, when: words.when(lock), who: words.who(lock) },
                )}
              </p>
            </div>
            {onUnlock !== undefined && (
              <Button
                size="sm"
                variant="secondary"
                aria-label={intl.formatMessage({ id: "planning.unlock.one" }, { seq: lock.seq })}
                onClick={(event) => {
                  onUnlock(lock, event.currentTarget);
                }}
              >
                {intl.formatMessage({ id: "planning.unlock.do" })}
              </Button>
            )}
          </li>
        ))}
      </ul>
    </Card>
  );
}
