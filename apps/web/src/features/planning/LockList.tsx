import { useEffect, useRef, type Ref, useImperativeHandle } from "react";
import { useIntl } from "react-intl";

import { Badge, Button, Card, focusRing } from "../../design-system";
import type { Edit } from "./edits";
import { useEditWords } from "./EditLines";
import type { Levels } from "./view";

export interface LockListProps {
  ref: Ref<HTMLElement>;
  locks: Edit[];
  levels: Levels;
  /** What a person who came here from a cell has to know. */
  notice?: string;
  /** Takes a lock away. Without it, the list is only read. */
  onUnlock?: (lock: Edit, button: HTMLElement) => void;
  /** The list had the focus, and is gone. */
  onGone: () => void;
}

/** The locks in force, the newest first. */
export function LockList({ ref, locks, levels, notice, onUnlock, onGone }: LockListProps) {
  const intl = useIntl();
  const words = useEditWords(levels);
  const card = useRef<HTMLElement>(null);
  useImperativeHandle(ref, () => card.current as HTMLElement);
  /** The focus is in here: a button that goes away with its lock does not say that it left. */
  const has = useRef(false);
  useEffect(() => {
    if (has.current && card.current?.contains(document.activeElement) === false)
      card.current.focus();
  }, [locks]);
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
        {notice}
      </p>
      <ul className="flex flex-col">
        {locks.map((lock) => (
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
