import { useId, type Ref } from "react";
import { useIntl } from "react-intl";
import { cx, focusRing } from "@horizon/web-kit/design-system";

import type { Surprise } from "./edits";

export interface PreviewWarningProps {
  /** The box to tick. */
  ref: Ref<HTMLInputElement>;
  surprises: Surprise[];
  /** Locks have some of the cells: what is said here is of the others. */
  aroundLocks: boolean;
  ticked: boolean;
  onTick: (ticked: boolean) => void;
  /** It was to be confirmed without the tick. */
  missing: boolean;
}

/** What an edit does that its author may not expect; the worst of it has to be ticked before it is confirmed. */
export function PreviewWarning({
  ref,
  surprises,
  aroundLocks,
  ticked,
  onTick,
  missing,
}: PreviewWarningProps) {
  const intl = useIntl();
  const id = useId();
  return (
    <div className="flex flex-col gap-2 rounded-control border border-warning p-3">
      <div role="alert" className="flex flex-col gap-1">
        <p className="font-medium text-warning">
          <span aria-hidden="true">⚠ </span>
          {intl.formatMessage({ id: "planning.warning.title" })}
        </p>
        {aroundLocks && surprises.some(({ kind }) => kind !== "rest") && (
          <p>{intl.formatMessage({ id: "planning.lock.ofOthers" })}</p>
        )}
        {surprises.map(({ kind, count }) => (
          <p key={kind}>{intl.formatMessage({ id: `planning.warning.${kind}` }, { count })}</p>
        ))}
      </div>
      {surprises.some(({ serious }) => serious) && (
        <div>
          <div className="flex items-start gap-2">
            <input
              ref={ref}
              id={id}
              type="checkbox"
              className={cx("mt-0.5 accent-accent", focusRing)}
              checked={ticked}
              aria-invalid={missing || undefined}
              aria-describedby={missing ? `${id}-missing` : undefined}
              onChange={(event) => {
                onTick(event.target.checked);
              }}
            />
            <label htmlFor={id} className="font-medium">
              {intl.formatMessage({ id: "planning.warning.tick" })}
            </label>
          </div>
          {missing && (
            <p id={`${id}-missing`} className="mt-1 font-medium text-danger">
              {intl.formatMessage({ id: "planning.warning.missing" })}
            </p>
          )}
        </div>
      )}
    </div>
  );
}
