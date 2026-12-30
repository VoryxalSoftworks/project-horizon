import type { ReactNode } from "react";
import { useIntl } from "react-intl";
import { Card, cx, focusRing } from "@horizon/web-kit/design-system";
import { useFormat } from "@horizon/web-kit/lib";

import { differenceOf, MEASURES, missing, valueOf, type Measure } from "./comparison";
import type { PolicyResult, SimulationGroup } from "./simulations";

/** The policies side by side: each measure in all, then each by segment. No colour says which is better: less stock
 * and more service pull in opposite ways. */
export function ComparisonTables({ results }: { results: SimulationGroup[] }) {
  const intl = useIntl();
  const all = results.find(({ segment }) => segment === null);
  if (all === undefined) return null;
  const segments = results.filter(({ segment }) => segment !== null);
  const [only] = segments;
  return (
    <>
      <h2 className="text-lg font-semibold">{intl.formatMessage({ id: "simulations.all" })}</h2>
      <Card>
        <PolicyTable
          caption={intl.formatMessage({ id: "simulations.all.caption" })}
          corner={intl.formatMessage({ id: "simulations.measure" })}
          policies={all.policies}
          rows={MEASURES.map((measure) => ({
            key: measure,
            name: intl.formatMessage({ id: `simulations.measure.${measure}` }),
            cells: all.policies.map((one) => (
              <Cell key={one.name} group={all} measure={measure} result={one} />
            )),
          }))}
        />
        <dl className="mt-4 flex flex-col gap-1 text-fg-muted">
          {MEASURES.map((measure) => (
            <div key={measure}>
              <dt className="inline font-medium">
                {intl.formatMessage({ id: `simulations.measure.${measure}` })}:
              </dt>{" "}
              <dd className="inline">
                {intl.formatMessage({ id: `simulations.measure.${measure}.about` })}
              </dd>
            </div>
          ))}
        </dl>
      </Card>
      <h2 className="text-lg font-semibold">
        {intl.formatMessage({ id: "simulations.bySegment" })}
      </h2>
      {segments.length === 1 && only !== undefined ? (
        <p>{intl.formatMessage({ id: "simulations.oneSegment" }, { segment: only.segment })}</p>
      ) : (
        MEASURES.map((measure) => (
          <Card key={measure}>
            <PolicyTable
              caption={intl.formatMessage(
                { id: "simulations.bySegment.caption" },
                { measure: intl.formatMessage({ id: `simulations.measure.${measure}` }) },
              )}
              corner={intl.formatMessage({ id: "inventory.by.segment" })}
              policies={all.policies}
              rows={segments.map((group) => ({
                key: group.segment ?? "",
                name: group.segment ?? "",
                cells: group.policies.map((one) => (
                  <Cell key={one.name} group={group} measure={measure} result={one} />
                )),
              }))}
            />
          </Card>
        ))
      )}
    </>
  );
}

interface PolicyTableProps {
  caption: string;
  /** What the rows are. */
  corner: string;
  policies: PolicyResult[];
  rows: { key: string; name: string; cells: ReactNode[] }[];
}

/** A column for each policy, the current one first. */
function PolicyTable({ caption, corner, policies, rows }: PolicyTableProps) {
  const intl = useIntl();
  return (
    <div
      role="region"
      aria-label={caption}
      // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- a wide table scrolls by keyboard
      tabIndex={0}
      className={cx("overflow-x-auto", focusRing)}
    >
      <table className="w-full text-sm">
        <caption className="mb-2 text-left font-medium">{caption}</caption>
        <thead className="text-left text-fg-muted">
          <tr>
            <th scope="col" className="pr-4">
              {corner}
            </th>
            {policies.map(({ name }, at) => (
              <th key={name} scope="col" className="max-w-56 pr-4 text-right wrap-anywhere">
                {at === 0 ? intl.formatMessage({ id: "simulations.current" }) : name}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map(({ key, name, cells }) => (
            <tr key={key} className="border-t border-line-subtle align-top">
              <th scope="row" className="py-2 pr-4 text-left font-normal">
                {name}
              </th>
              {cells}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

interface CellProps {
  group: SimulationGroup;
  measure: Measure;
  result: PolicyResult;
}

function Cell({ group, measure, result }: CellProps) {
  const intl = useIntl();
  const value = valueOf(useFormat(), measure, result);
  const difference = differenceOf(intl, measure, result);
  return (
    <td className="py-2 pr-4 text-right tabular-nums">
      {value ?? <span className="text-fg-muted">{missing(intl, measure, group)}</span>}
      {difference !== undefined && (
        <>
          <span className="sr-only">, {difference.long}</span>
          <span aria-hidden="true" className="block text-fg-muted">
            {difference.short}
          </span>
        </>
      )}
    </td>
  );
}
