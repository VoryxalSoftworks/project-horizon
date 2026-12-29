import { useId } from "react";
import { useIntl } from "react-intl";
import { Failure } from "@horizon/web-kit/lib";
import { cx, focusRing } from "@horizon/web-kit/design-system";

import { errorMessage } from "./messages";
import type { RangesState } from "./useRanges";

export interface RangeSwitchProps {
  on: boolean;
  onChange: (on: boolean) => void;
  ranges: RangesState;
  /** How many periods the table has. */
  periods: number;
}

/** Shows the ranges under the numbers, and says what they are, what they do not cover, or why there are none. */
export function RangeSwitch({ on, onChange, ranges, periods }: RangeSwitchProps) {
  const intl = useIntl();
  const id = useId();
  const { unavailable, measured, code } = ranges;
  return (
    <div className="flex flex-col gap-2 text-sm">
      <div className="flex items-center gap-2">
        <input
          id={id}
          type="checkbox"
          className={cx("accent-accent", focusRing)}
          checked={on}
          onChange={(event) => {
            onChange(event.target.checked);
          }}
        />
        <label htmlFor={id} className="font-medium">
          {intl.formatMessage({ id: "planning.ranges.show" })}
        </label>
      </div>
      <div role="status" className="flex flex-col gap-1 text-fg-muted">
        {on && <p>{intl.formatMessage({ id: `planning.ranges.${unavailable ?? "about"}` })}</p>}
        {on && unavailable === null && measured < periods && (
          <p>{intl.formatMessage({ id: "planning.ranges.untested" })}</p>
        )}
      </div>
      {on && code !== undefined && (
        <Failure
          code={code}
          message={(one) =>
            one === "unauthenticated" ? errorMessage(one) : "planning.ranges.failed"
          }
          onRetry={ranges.retry}
        />
      )}
    </div>
  );
}
