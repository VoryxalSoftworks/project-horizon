import { Link } from "@tanstack/react-router";
import { useIntl } from "react-intl";
import { cx } from "@horizon/web-kit/design-system";
import { useFormat } from "@horizon/web-kit/lib";

import type { Counts, Group, StockState } from "./api";
import { daysOf, stateName } from "./messages";
import { groupsOf, STATES, type By, type View } from "./view";

export interface GroupTableProps {
  groups: Group[];
  total: Counts;
  view: View;
  by: By;
}

/** How many item-locations are in each state, by group. A count leads to them, and a group's name to what is in it. */
export function GroupTable({ groups, total, view, by }: GroupTableProps) {
  const intl = useIntl();
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead className="text-left text-fg-muted">
          <tr>
            <th scope="col" className="pr-3">
              {intl.formatMessage({ id: `inventory.by.${by}` })}
            </th>
            <th scope="col" className="pr-3 text-right">
              {intl.formatMessage({ id: "inventory.itemLocations" })}
            </th>
            {STATES.map((state) => (
              <th key={state} scope="col" className="pr-3 text-right">
                {stateName(intl, state)}
              </th>
            ))}
            <th scope="col" className="text-right">
              {intl.formatMessage({ id: "inventory.medianCoverage" })}
            </th>
          </tr>
        </thead>
        <tbody>
          <Row
            name={intl.formatMessage({ id: "inventory.total" })}
            counts={total}
            view={view}
            total
          />
          {groups.map((group) => (
            <GroupRow key={group.code ?? ""} group={group} view={view} by={by} />
          ))}
        </tbody>
      </table>
    </div>
  );
}

function GroupRow({ group, view, by }: { group: Group; view: View; by: By }) {
  const intl = useIntl();
  const { code } = group;
  if (code === null)
    return <Row name={intl.formatMessage({ id: "inventory.notInRun" })} counts={group} />;
  const inside: View =
    by === "segment"
      ? { ...groupsOf(view), segment: code, by: "location" }
      : { ...groupsOf(view), location: code, by: undefined };
  return <Row name={code} counts={group} view={{ ...view, group: code }} inside={inside} />;
}

interface RowProps {
  name: string;
  counts: Counts;
  /** The view whose list the counts lead to; without it, they lead nowhere. */
  view?: View;
  /** What is in the group: its other grouping. */
  inside?: View;
  total?: boolean;
}

function Row({ name, counts, view, inside, total = false }: RowProps) {
  const intl = useIntl();
  const { number } = useFormat();
  const days = counts.median_coverage_days;
  return (
    <tr className={total ? "font-medium" : "border-t border-line-subtle"}>
      <th scope="row" className={cx("py-2 pr-3 text-left wrap-anywhere", !total && "font-normal")}>
        {inside === undefined ? (
          name
        ) : (
          <Link to="/inventory" search={inside} className="text-accent underline">
            {name}
          </Link>
        )}
      </th>
      <td className="pr-3 text-right tabular-nums">{number(counts.item_locations)}</td>
      {STATES.map((state) => (
        <td key={state} className="pr-3 text-right tabular-nums">
          {view === undefined || counts[state] === 0 ? (
            number(counts[state])
          ) : (
            <Link
              to="/inventory"
              search={listOf(view, state, total)}
              resetScroll={false}
              className="text-accent underline"
              aria-label={intl.formatMessage(
                { id: "inventory.countOf" },
                { state: stateName(intl, state), group: name, count: number(counts[state]) },
              )}
            >
              {number(counts[state])}
            </Link>
          )}
        </td>
      ))}
      <td className="text-right tabular-nums">{days === null ? "–" : daysOf(intl, days)}</td>
    </tr>
  );
}

function listOf(view: View, state: StockState, total: boolean): View {
  return { ...groupsOf(view), state, group: total ? undefined : view.group };
}
