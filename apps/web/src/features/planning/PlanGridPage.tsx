import { useEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";

import { Badge } from "../../design-system";
import { Failure } from "../../lib/Failure";
import { useLoad } from "../../lib/useLoad";
import { getPlan, type Plan } from "./api";
import { GridTable } from "./GridTable";
import { errorMessage, statusName } from "./messages";
import { useGrid } from "./useGrid";
import { ViewControls } from "./ViewControls";
import {
  addressOf,
  fitsAddress,
  toggled,
  viewOf,
  type Levels,
  type View,
  type ViewSearch,
} from "./view";

export interface PlanGridPageProps {
  planId: string;
  /** The view, as the address has it. */
  search: ViewSearch;
  /** `replace`: not a step to go back to. */
  onSearch: (search: ViewSearch, replace: boolean) => void;
}

/** One plan version's numbers at any level of its hierarchies. */
export function PlanGridPage({ planId, search, onSearch }: PlanGridPageProps) {
  const intl = useIntl();
  const [attempt, setAttempt] = useState(0);
  const found = useLoad(() => getPlan(planId), JSON.stringify([planId, attempt]));
  return (
    <div className="flex flex-col gap-4">
      {found.kind !== "ready" && (
        <h1 className="text-2xl font-semibold">{intl.formatMessage({ id: "planning.title" })}</h1>
      )}
      {found.kind === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {found.kind === "failed" && (
        <Failure
          message={errorMessage}
          // An id that is none cannot be a plan's.
          code={found.code === "validation_failed" ? "plan_version_not_found" : found.code}
          onRetry={() => {
            setAttempt((before) => before + 1);
          }}
        />
      )}
      {found.kind === "ready" && (
        <PlanGrid {...found.value} search={search} onSearch={onSearch} key={planId} />
      )}
    </div>
  );
}

interface PlanGridProps extends Pick<PlanGridPageProps, "search" | "onSearch"> {
  plan: Plan;
  levels: Levels;
}

function PlanGrid({ plan, levels, search, onSearch }: PlanGridProps) {
  const intl = useIntl();
  const view = viewOf(search, levels);
  const grid = useGrid(plan.id, view);
  /** The address that a change was refused at, for being too long: the message goes with it. */
  const [refusedAt, setRefusedAt] = useState<string>();
  const here = JSON.stringify(addressOf(view, levels));
  // Two changes can come before the address has the first one.
  const latest = useRef(view);
  useEffect(() => {
    latest.current = view;
  });
  const show = (next: View, replace = false) => {
    const address = addressOf(next, levels);
    const fits = fitsAddress(address);
    setRefusedAt(fits ? undefined : here);
    if (fits) {
      latest.current = next;
      onSearch(address, replace);
    }
    return fits;
  };
  return (
    <>
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="text-2xl font-semibold">{plan.name}</h1>
        <Badge>{statusName(intl, plan.status)}</Badge>
        <p className="text-fg-muted">
          {intl.formatMessage(
            { id: "planning.version" },
            { scope: plan.scope, version: plan.version },
          )}
        </p>
      </div>
      <p className="text-sm text-fg-muted">{intl.formatMessage({ id: "planning.noEdits" })}</p>
      <ViewControls planId={plan.id} levels={levels} view={view} onView={show} />
      {refusedAt === here && <p role="alert">{intl.formatMessage({ id: "planning.view.full" })}</p>}
      {(grid.state === "loading" || grid.state === "preparing") && (
        <p role="status">
          {intl.formatMessage({
            id: grid.state === "loading" ? "common.loading" : "planning.preparing",
          })}
        </p>
      )}
      {grid.state === "failed" && (
        <Failure
          message={errorMessage}
          code={grid.code ?? "unexpected"}
          onRetry={() => {
            grid.read([]);
          }}
        />
      )}
      {grid.state === "ready" &&
        (grid.lines.length === 0 || grid.periods.length === 0 ? (
          <p role="status">
            {intl.formatMessage({
              id: grid.periods.length === 0 ? "planning.noPeriods" : "planning.empty",
            })}
          </p>
        ) : (
          <GridTable
            label={intl.formatMessage({ id: "planning.table" }, { name: plan.name })}
            lines={grid.lines}
            periods={grid.periods}
            bucket={view.bucket}
            levels={view.rows}
            onToggle={(path) => {
              show(toggled(latest.current, path), true);
            }}
            onRead={grid.read}
          />
        ))}
    </>
  );
}
