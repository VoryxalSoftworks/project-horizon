import { useId } from "react";
import { useIntl } from "react-intl";
import { cx, focusRing } from "@horizon/web-kit/design-system";

import { RULES, WINDOWS, yearOf, type PlanBucket, type Share } from "./edits";

export interface RuleChoiceProps {
  value: Share;
  onChange: (share: Share) => void;
  /** The plan's own periods, once a preview said what they are. */
  bucket?: PlanBucket;
  /** Why every rule gives the same: only the chosen one is left. */
  same?: "zero" | "one";
  /** The request was sent with this choice: it stays, and keeps the focus. */
  fixed: boolean;
}

/** How a total is shared between the series: three ways, each with what it does to the same example. */
export function RuleChoice({ value, onChange, bucket, same, fixed }: RuleChoiceProps) {
  const intl = useIntl();
  const id = useId();
  const change = (share: Share) => {
    if (!fixed) onChange(share);
  };
  return (
    <fieldset
      aria-describedby={same === undefined ? `${id}-example` : `${id}-example ${id}-same`}
      className="flex flex-col gap-2"
    >
      <legend className="mb-1 font-medium">{intl.formatMessage({ id: "planning.rule" })}</legend>
      <p id={`${id}-example`} className="text-fg-muted">
        {intl.formatMessage({ id: "planning.rule.example" })}
      </p>
      {RULES.map((rule) => {
        const chosen = value.rule === rule;
        return (
          <div key={rule} className="flex items-start gap-2">
            <input
              id={`${id}-${rule}`}
              type="radio"
              name={id}
              className={cx("mt-1 accent-accent", focusRing)}
              checked={chosen}
              disabled={same !== undefined && !chosen}
              aria-disabled={fixed || undefined}
              aria-describedby={`${id}-${rule}-about`}
              onChange={() => {
                change({ ...value, rule });
              }}
            />
            <div>
              <label htmlFor={`${id}-${rule}`} className="font-medium">
                {intl.formatMessage({ id: `planning.rule.${rule}` })}
              </label>
              <p id={`${id}-${rule}-about`} className="text-fg-muted">
                {intl.formatMessage({ id: `planning.rule.${rule}.example` })}
              </p>
            </div>
          </div>
        );
      })}
      {value.rule === "reference" && (
        <div className="ml-6 flex flex-wrap items-center gap-2">
          <label htmlFor={`${id}-window`}>{intl.formatMessage({ id: "planning.window" })}</label>
          <select
            id={`${id}-window`}
            aria-disabled={fixed || undefined}
            className={cx("h-9 rounded-control border border-line bg-surface px-2", focusRing)}
            value={value.periods ?? (bucket === undefined ? "" : yearOf(bucket))}
            onChange={(event) => {
              change({ ...value, periods: Number(event.target.value) });
            }}
          >
            {bucket === undefined ? (
              <option value="">{intl.formatMessage({ id: "planning.window.year" })}</option>
            ) : (
              WINDOWS[bucket].map((count) => (
                <option key={count} value={count}>
                  {intl.formatMessage(
                    { id: "planning.window.last" },
                    { bucket, count, year: count === yearOf(bucket) ? "yes" : "no" },
                  )}
                </option>
              ))
            )}
          </select>
        </div>
      )}
      {same !== undefined && (
        <p id={`${id}-same`}>{intl.formatMessage({ id: `planning.rule.same.${same}` })}</p>
      )}
    </fieldset>
  );
}
