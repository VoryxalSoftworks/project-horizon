import { useEffect, useRef, useState } from "react";
import { useIntl, type IntlShape } from "react-intl";

import { Failure } from "../../lib/Failure";
import { useLoad } from "../../lib/useLoad";
import { getPlan, readDemandTypes, typesOf, type Plan } from "./api";
import { GridTable } from "./GridTable";
import { errorMessage } from "./messages";
import { PlanHeader } from "./PlanHeader";
import { RangeSwitch } from "./RangeSwitch";
import { useGrid } from "./useGrid";
import { useRanges } from "./useRanges";
import { ViewControls } from "./ViewControls";
import {
  addressOf,
  fitsAddress,
  toggled,
  viewOf,
  type DemandType,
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

/** The refusals of a request that names no demand type, or one that the plan does not have. */
const UNTYPED = new Set(["demand_type_required", "invalid_grid_query"]);

interface PlanGridProps extends Pick<PlanGridPageProps, "search" | "onSearch"> {
  plan: Plan;
  levels: Levels;
}

function PlanGrid({ plan, levels, search, onSearch }: PlanGridProps) {
  const intl = useIntl();
  const [types, setTypes] = useState(() => typesOf(plan));
  const view = viewOf(search, levels, types);
  const grid = useGrid(plan.id, view);
  const withRanges = view.ranges === true;
  const ranges = useRanges(plan.id, view, withRanges, grid);
  /** A plan says its demand types only once it was opened: the first answer, or a refusal, means that it was. */
  const canAskTypes =
    types === null && (grid.state === "ready" || UNTYPED.has(grid.code ?? "")) ? grid.state : "no";
  const shown = JSON.stringify(view);
  /** The view that the types could not be read at: another one asks for them again. */
  const [untypedAt, setUntypedAt] = useState<string>();
  useEffect(() => {
    if (canAskTypes === "no") return;
    let current = true;
    const settle = (found: DemandType[] | null) => {
      if (!current) return;
      setTypes(found);
      setUntypedAt(found === null ? shown : undefined);
    };
    readDemandTypes(plan.id).then(settle, () => {
      settle(null);
    });
    return () => {
      current = false;
    };
  }, [canAskTypes, plan.id, shown]);
  const asking = canAskTypes === "failed" && untypedAt !== shown;
  const demand = demandShown(intl, view, types, untypedAt === shown ? grid.demand : null);
  /** The address that a change was refused at, for being too long: the message goes with it. */
  const [refusedAt, setRefusedAt] = useState<string>();
  const here = JSON.stringify(addressOf(view, levels, types));
  // Two changes can come before the address has the first one.
  const latest = useRef(view);
  useEffect(() => {
    latest.current = view;
  });
  const show = (next: View, replace = false) => {
    const address = addressOf(next, levels, types);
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
      <PlanHeader plan={plan} />
      <p className="text-sm text-fg-muted">{intl.formatMessage({ id: "planning.noEdits" })}</p>
      <ViewControls
        planId={plan.id}
        levels={levels}
        types={types ?? []}
        view={view}
        onView={show}
      />
      {demand !== undefined && <p className="text-sm">{demand}</p>}
      <RangeSwitch
        on={withRanges}
        onChange={(on) => {
          show({ ...latest.current, ranges: on || undefined }, true);
        }}
        ranges={ranges}
        periods={grid.periods.length}
      />
      {refusedAt === here && <p role="alert">{intl.formatMessage({ id: "planning.view.full" })}</p>}
      {(grid.state === "loading" || grid.state === "preparing" || asking) && (
        <p role="status">
          {intl.formatMessage({
            id: grid.state === "preparing" ? "planning.preparing" : "common.loading",
          })}
        </p>
      )}
      {grid.state === "failed" && !asking && (
        <Failure
          message={errorMessage}
          code={grid.code ?? "unexpected"}
          onRetry={() => {
            setUntypedAt(undefined);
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
            ranges={withRanges && ranges.unavailable === null ? ranges : undefined}
            onToggle={(path) => {
              show(toggled(latest.current, path), true);
            }}
            onRead={grid.read}
          />
        ))}
    </>
  );
}

/** Which demand the numbers are of, in words, for a plan of several kinds. `answered`: what the API says of its numbers
 * when the plan's own list could not be read. */
function demandShown(
  intl: IntlShape,
  view: View,
  types: DemandType[] | null,
  answered: DemandType | null,
): string | undefined {
  const type = types === null ? answered : view.type;
  if (type === null || type === undefined) return undefined;
  return intl.formatMessage(
    { id: types === null ? "planning.demand.alone" : "planning.demand.shown" },
    { type: intl.formatMessage({ id: `data.value.${type}` }) },
  );
}
