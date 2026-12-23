import type { ReactNode } from "react";
import { useIntl } from "react-intl";

import { columnName, valueName } from "./messages";

export interface CodesTableProps<T extends { keys: Record<string, string> }> {
  label: string;
  rows: readonly T[];
  /** The columns after the codes. */
  columns: readonly { name: string; numeric?: boolean; cell: (row: T) => ReactNode }[];
  rowKey: (row: T) => string;
}

/** Rows that belong to series: a column for each code of the grain, then the given columns. */
export function CodesTable<T extends { keys: Record<string, string> }>({
  label,
  rows,
  columns,
  rowKey,
}: CodesTableProps<T>) {
  const intl = useIntl();
  const keys = Object.keys(rows[0]?.keys ?? {});
  return (
    // Focusable, so that a keyboard can scroll it.
    // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex
    <div role="group" aria-label={label} tabIndex={0} className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead className="text-left text-fg-muted">
          <tr>
            {keys.map((key) => (
              <th key={key} scope="col" className="py-1 pr-4">
                {columnName(intl, key)}
              </th>
            ))}
            {columns.map(({ name, numeric }) => (
              <th key={name} scope="col" className={numeric ? "py-1 pr-4 text-right" : "py-1 pr-4"}>
                {name}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={rowKey(row)} className="border-t border-line-subtle">
              {keys.map((key) => (
                <td key={key} className="py-1 pr-4">
                  {key === "demand_type" ? valueName(intl, row.keys[key] ?? "") : row.keys[key]}
                </td>
              ))}
              {columns.map(({ name, numeric, cell }) => (
                <td
                  key={name}
                  className={numeric ? "py-1 pr-4 text-right tabular-nums" : "py-1 pr-4"}
                >
                  {cell(row)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
