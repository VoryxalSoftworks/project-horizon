import { useState } from "react";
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
          code={found.code}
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
  const [full, setFull] = useState(false);
  const show = (next: View, replace = false) => {
    const address = addressOf(next, levels);
    const fits = fitsAddress(address);
    setFull(!fits);
    if (fits) onSearch(address, replace);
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
      <ViewControls
        planId={plan.id}
        levels={levels}
        view={view}
        onView={(next) => {
          show(next);
        }}
      />
      {full && <p role="alert">{intl.formatMessage({ id: "planning.view.full" })}</p>}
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
            onToggle={(path) => {
              show(toggled(view, path), true);
            }}
            onRead={grid.read}
          />
        ))}
    </>
  );
}
