import type { IntlShape } from "react-intl";

import { levelLabel } from "../features/planning/messages";
import { rowsOf, type Levels, type View } from "../features/planning/view";

const CODES = 5; // of a filter that are named; the others are counted

/** What of the plan a sheet has, in words: a total typed in it goes to that alone, and to no more of the plan. */
export function describeView(intl: IntlShape, view: View, levels: Levels): string {
  const filters = Object.entries(view.filters).flatMap(([name, codes]) =>
    rowsOf(name).map((level) =>
      intl.formatMessage(
        { id: "planning.edits.scope" },
        {
          level: levelLabel(intl, level, levels),
          codes: codes.slice(0, CODES).join(", "),
          more: Math.max(0, codes.length - CODES),
        },
      ),
    ),
  );
  return [
    view.rows.map((level) => levelLabel(intl, level, levels)).join(" › "),
    filters.length === 0
      ? intl.formatMessage({ id: "excel.read.noFilter" })
      : intl.formatMessage({ id: "excel.view.only" }, { filters: filters.join("; ") }),
    intl.formatMessage({ id: `planning.bucket.${view.bucket ?? "own"}` }),
    ...(view.type === undefined ? [] : [intl.formatMessage({ id: `data.value.${view.type}` })]),
  ].join(" | ");
}
