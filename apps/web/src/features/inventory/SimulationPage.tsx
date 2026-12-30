import { Link } from "@tanstack/react-router";
import { useRef } from "react";
import { useIntl, type IntlShape } from "react-intl";
import { Button, Card } from "@horizon/web-kit/design-system";
import { useFormat, useLoad } from "@horizon/web-kit/lib";

import { useAccount } from "../../auth/AuthProvider";
import type { MessageId } from "../../i18n/locales";
import { ComparisonTables } from "./ComparisonTables";
import { simulationError, simulationFailure, skippedMessage } from "./messages";
import { DAYS } from "./simulationForm";
import {
  getRun,
  SEGMENTS,
  type SimulatedPolicy,
  type Simulation,
  type SimulationGroup,
} from "./simulations";
import { scopeWords, StatusBadge } from "./SimulationWords";
import { useSimulation } from "./useSimulation";

/** One simulation: what was asked, its state, and the policies side by side once it completes. */
export function SimulationPage({
  simulationId,
  canAsk,
}: {
  simulationId: string;
  canAsk: boolean;
}) {
  const intl = useIntl();
  const heading = useRef<HTMLHeadingElement>(null);
  const { value, code, stopped, refresh } = useSimulation(simulationId);
  return (
    <div className="flex max-w-6xl flex-col gap-4">
      <Link to="/inventory/simulations" className="text-sm text-accent underline">
        {intl.formatMessage({ id: "simulations.toList" })}
      </Link>
      <h1 ref={heading} tabIndex={-1} className="text-2xl font-semibold focus:outline-none">
        {intl.formatMessage({ id: "simulations.one" })}
      </h1>
      <p className="font-medium">{intl.formatMessage({ id: "simulations.noPromise" })}</p>
      {/* One region from the first read on, so that a screen reader is told when the simulation ends. */}
      <div role="status" className="flex flex-wrap items-center gap-2">
        {value === undefined && code === undefined && intl.formatMessage({ id: "common.loading" })}
        {value !== undefined && (
          <>
            <StatusBadge status={value.status} />
            <span>{intl.formatMessage({ id: `simulations.told.${value.status}` })}</span>
            {stopped && code === undefined && (
              <span>{intl.formatMessage({ id: "simulations.late" })}</span>
            )}
          </>
        )}
      </div>
      {code !== undefined && (
        <p role="alert">{intl.formatMessage({ id: simulationError(code) })}</p>
      )}
      {(stopped || (code !== undefined && value === undefined)) &&
        code !== "simulation_not_found" && (
          <Button
            size="sm"
            variant="secondary"
            className="self-start"
            onClick={() => {
              refresh();
              heading.current?.focus(); // the button goes once the answer is here
            }}
          >
            {intl.formatMessage({ id: "data.upload.refresh" })}
          </Button>
        )}
      {value !== undefined && (
        <>
          {value.error_code !== null && (
            <p className="font-medium text-danger">
              {intl.formatMessage({ id: simulationFailure(value.error_code) })}
            </p>
          )}
          {canAsk && value.status !== "running" && (
            <Link
              to="/inventory/simulations/new"
              search={{ from: value.id }}
              className="self-start text-accent underline"
            >
              {intl.formatMessage({ id: "simulations.again" })}
            </Link>
          )}
          <Asked simulation={value} />
          {value.results !== null && (
            <Results results={value.results} skipped={value.skipped ?? {}} />
          )}
        </>
      )}
    </div>
  );
}

/** What was asked for, by whom and when. */
function Asked({ simulation }: { simulation: Simulation }) {
  const intl = useIntl();
  const { day, number } = useFormat();
  const { me } = useAccount();
  const run = useLoad(() => getRun(simulation.run_id), simulation.run_id);
  const gone = run.kind === "failed" && run.code === "run_not_found"; // retention deletes runs
  return (
    <Card title={intl.formatMessage({ id: "simulations.asked" })}>
      <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1">
        <dt className="text-fg-muted">{intl.formatMessage({ id: "simulations.column.made" })}</dt>
        <dd>
          {intl.formatDate(simulation.created_at, { dateStyle: "short", timeStyle: "medium" })}
        </dd>
        <dt className="text-fg-muted">{intl.formatMessage({ id: "simulations.column.by" })}</dt>
        <dd>
          {intl.formatMessage({
            id:
              simulation.created_by === me.user_id ? "planning.edits.you" : "planning.edits.other",
          })}
        </dd>
        <dt className="text-fg-muted">{intl.formatMessage({ id: "simulations.run" })}</dt>
        <dd>
          {gone ? (
            intl.formatMessage({ id: "simulations.runDeleted" })
          ) : (
            <Link
              to="/forecast-runs/$runId"
              params={{ runId: simulation.run_id }}
              className="text-accent underline"
            >
              {run.kind === "ready"
                ? intl.formatMessage(
                    { id: "simulations.runOf" },
                    { scope: run.value.scope, first: day(run.value.as_of) },
                  )
                : intl.formatMessage({ id: "simulations.openRun" })}
            </Link>
          )}
        </dd>
        <dt className="text-fg-muted">{intl.formatMessage({ id: "simulations.column.scope" })}</dt>
        <dd className="wrap-anywhere">{scopeWords(intl, simulation.scope)}</dd>
        {simulation.policies.map((policy) => (
          <div key={policy.name} className="contents">
            <dt className="max-w-56 text-fg-muted wrap-anywhere">{policy.name}</dt>
            <dd>{changesOf(intl, number, policy)}</dd>
          </div>
        ))}
      </dl>
    </Card>
  );
}

/** What a policy changes, in words: "lead time 3 days; service level AX 99.9%". */
function changesOf(
  intl: IntlShape,
  number: ReturnType<typeof useFormat>["number"],
  policy: SimulatedPolicy,
): string {
  const days = DAYS.flatMap((field) => {
    const value = policy[field];
    return value == null
      ? []
      : [
          intl.formatMessage(
            { id: "simulations.change.days" },
            { what: intl.formatMessage({ id: `simulations.change.${field}` }), days: value },
          ),
        ];
  });
  const levels = SEGMENTS.flatMap((segment) => {
    const level = policy.service_levels?.[segment];
    return level === undefined
      ? []
      : [`${segment} ${number(level, { style: "percent", maximumFractionDigits: 10 })}`];
  });
  const told =
    levels.length === 0
      ? days
      : [
          ...days,
          intl.formatMessage(
            { id: "simulations.change.levels" },
            { levels: intl.formatList(levels) },
          ),
        ];
  return told.join("; ");
}

interface ResultsProps {
  results: SimulationGroup[];
  skipped: Record<string, number>;
}

function Results({ results, skipped }: ResultsProps) {
  const intl = useIntl();
  const compared = results.find(({ segment }) => segment === null)?.item_locations ?? 0;
  const counts = new Map<MessageId, number>(); // the reasons that this app does not know are one
  for (const [reason, count] of Object.entries(skipped)) {
    const why = skippedMessage(reason);
    if (count > 0) counts.set(why, (counts.get(why) ?? 0) + count);
  }
  const out = [...counts];
  if (compared === 0 && out.length === 0)
    return <p>{intl.formatMessage({ id: "simulations.nothingFits" })}</p>;
  return (
    <>
      {compared === 0 ? (
        <p>{intl.formatMessage({ id: "simulations.allLeftOut" })}</p>
      ) : (
        <ComparisonTables results={results} />
      )}
      <h2 className="text-lg font-semibold">{intl.formatMessage({ id: "simulations.counted" })}</h2>
      <div className="grid items-start gap-4 md:grid-cols-2">
        {compared > 0 && <Compared results={results} />}
        <LeftOut skipped={out} />
      </div>
    </>
  );
}

/** How many were compared, and how many of them have no cost. */
function Compared({ results }: { results: SimulationGroup[] }) {
  const intl = useIntl();
  const { number } = useFormat();
  return (
    <Card>
      <CountTable
        caption={intl.formatMessage({ id: "simulations.compared" })}
        head={[
          intl.formatMessage({ id: "inventory.by.segment" }),
          intl.formatMessage({ id: "inventory.itemLocations" }),
          intl.formatMessage({ id: "simulations.unpriced" }),
        ]}
        rows={results.map(({ segment, item_locations, unpriced }) => [
          segment ?? intl.formatMessage({ id: "inventory.total" }),
          number(item_locations),
          number(unpriced),
        ])}
      />
      <p className="mt-3 text-fg-muted">
        {intl.formatMessage({ id: "simulations.unpricedAbout" })}
      </p>
    </Card>
  );
}

function LeftOut({ skipped }: { skipped: [MessageId, number][] }) {
  const intl = useIntl();
  const { number } = useFormat();
  return (
    <Card>
      {skipped.length === 0 ? (
        <p>{intl.formatMessage({ id: "simulations.noneLeftOut" })}</p>
      ) : (
        <>
          <CountTable
            caption={intl.formatMessage({ id: "simulations.leftOut" })}
            head={[
              intl.formatMessage({ id: "simulations.why" }),
              intl.formatMessage({ id: "inventory.itemLocations" }),
            ]}
            rows={skipped.map(([why, count]) => [intl.formatMessage({ id: why }), number(count)])}
          />
          <p className="mt-3 text-fg-muted">
            {intl.formatMessage({ id: "simulations.leftOutAbout" })}
          </p>
        </>
      )}
    </Card>
  );
}

/** Rows of a name and its counts. */
function CountTable({
  caption,
  head,
  rows,
}: {
  caption: string;
  head: string[];
  rows: string[][];
}) {
  return (
    <table className="w-full text-sm">
      <caption className="mb-2 text-left font-medium">{caption}</caption>
      <thead className="text-left text-fg-muted">
        <tr>
          {head.map((name, at) => (
            <th key={name} scope="col" className={at === 0 ? "pr-3" : "pl-3 text-right"}>
              {name}
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {rows.map(([name = "", ...counts]) => (
          <tr key={name} className="border-t border-line-subtle align-top">
            <th scope="row" className="py-2 pr-3 text-left font-normal">
              {name}
            </th>
            {counts.map((count, at) => (
              <td key={head[at + 1]} className="py-2 pl-3 text-right tabular-nums">
                {count}
              </td>
            ))}
          </tr>
        ))}
      </tbody>
    </table>
  );
}
