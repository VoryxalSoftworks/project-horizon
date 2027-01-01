import { useId } from "react";
import { useIntl } from "react-intl";
import { cx, focusRing } from "@horizon/web-kit/design-system";
import { useFormat } from "@horizon/web-kit/lib";

import type { Forecast } from "../customers/api";
import type { Line } from "./api";
import { PeriodRange } from "./periods";

const head = "sticky top-0 z-10 border-b border-line bg-surface-raised px-3 py-2 font-medium";
const cell = "border-b border-line-subtle px-3 py-2";
const NONE = "–";

/** One page of a forecast: an item, or an item at a location, in each row, and a period in each column. */
export function ForecastTable({ forecast, lines }: { forecast: Forecast; lines: readonly Line[] }) {
  const intl = useIntl();
  const { number } = useFormat();
  const caption = useId();
  const title = (id: "lines.item" | "lines.ownCode" | "lines.unit" | "lines.location") => (
    <th scope="col" className={cx(head, "text-left", id === "lines.item" && "left-0 z-20")}>
      {intl.formatMessage({ id })}
    </th>
  );
  return (
    <div
      role="region"
      aria-labelledby={caption}
      // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- a wide table scrolls by keyboard
      tabIndex={0}
      className={cx("max-h-[70vh] overflow-auto rounded-card border border-line", focusRing)}
    >
      <table className="border-separate border-spacing-0 text-sm">
        <caption id={caption} className="px-3 py-2 text-left text-fg-muted">
          {intl.formatMessage(
            { id: forecast.by_location ? "lines.captionByLocation" : "lines.caption" },
            { name: forecast.name },
          )}
        </caption>
        <thead>
          <tr>
            {title("lines.item")}
            {title("lines.ownCode")}
            {forecast.by_location && title("lines.location")}
            {title("lines.unit")}
            {forecast.periods.map((start, index) => (
              <th key={start} scope="col" className={cx(head, "text-right whitespace-nowrap")}>
                <PeriodRange from={start} until={forecast.periods[index + 1] ?? forecast.until} />
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {lines.map((line) => (
            <tr key={line.place}>
              <th
                scope="row"
                className={cx(cell, "sticky left-0 max-w-64 bg-surface text-left font-medium")}
              >
                {line.item_code}{" "}
                {line.description !== null && (
                  <span className="block truncate font-normal text-fg-muted">
                    {line.description}
                  </span>
                )}
              </th>
              <td className={cx(cell, "whitespace-nowrap")}>{line.own_code ?? NONE}</td>
              {forecast.by_location && (
                <td className={cell}>
                  {line.location_code ?? NONE}{" "}
                  {line.location_name !== null && (
                    <span className="block text-fg-muted">{line.location_name}</span>
                  )}
                </td>
              )}
              <td className={cell}>{line.unit ?? NONE}</td>
              {line.quantities.map((quantity, index) => (
                <td
                  key={forecast.periods[index] ?? index}
                  className={cx(cell, "text-right tabular-nums")}
                >
                  {number(quantity, { maximumFractionDigits: 3 })}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
