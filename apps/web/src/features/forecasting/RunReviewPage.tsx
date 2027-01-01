import { Link } from "@tanstack/react-router";
import { lazy, Suspense, useEffect, useMemo, useState } from "react";
import { useIntl } from "react-intl";

import { Button, Card, TextField } from "../../design-system";
import { ExportButton } from "../../lib/ExportButton";
import { useFormat } from "../../lib/format";
import {
  getChart,
  getRun,
  listSeries,
  requestExport,
  runsOf,
  type RunReview,
  type Series,
} from "./api";
import { CancelRun, type Cancelled } from "./CancelRun";
import { errorMessage, reasonMessage, stateMessage } from "./messages";
import { stateOf, type RunState } from "./state";
import { useFollowedRuns } from "./useFollowedRuns";
import { useLoad } from "../../lib/useLoad";
import { usePages } from "../../lib/usePages";

// ECharts is loaded with the first chart, not with the app.
const SeriesChart = lazy(() =>
  import("./SeriesChart").then((module) => ({ default: module.SeriesChart })),
);

/** How long the search waits after the last key before it asks the API. */
export const SEARCH_DELAY_MS = 300;

function seriesName(series: Series): string {
  return [series.item_code, series.location_code, series.customer_code, series.channel_code]
    .filter((code) => code !== "")
    .join(" · ");
}

export interface RunReviewPageProps {
  runId: string;
  /** Whether the user may compare inventory policies on a run. */
  canSimulate?: boolean;
  /** Whether the user may cancel a run: who may start one. */
  canCancel?: boolean;
}

/** One run: its manifest and accuracy, a series picker, the series' fan chart and the export. */
export function RunReviewPage({
  runId,
  canSimulate = false,
  canCancel = false,
}: RunReviewPageProps) {
  const intl = useIntl();
  const run = useLoad(() => getRun(runId), runId);

  return (
    <div className="flex max-w-6xl flex-col gap-4">
      <h1 className="text-2xl font-semibold">{intl.formatMessage({ id: "review.title" })}</h1>
      {run.kind === "loading" && (
        <p role="status">{intl.formatMessage({ id: "review.loading" })}</p>
      )}
      {run.kind === "failed" && (
        <p role="alert">{intl.formatMessage({ id: errorMessage(run.code) })}</p>
      )}
      {run.kind === "ready" && (
        <Followed key={runId} run={run.value} canSimulate={canSimulate} canCancel={canCancel} />
      )}
    </div>
  );
}

/** The run as it is now: one under way updates by itself. */
function Followed({
  run,
  canSimulate,
  canCancel,
}: {
  run: RunReview;
  canSimulate: boolean;
  canCancel: boolean;
}) {
  const [outcome, setOutcome] = useState<Cancelled>();
  const given = useMemo(() => [run], [run]);
  const scope = useLoad(() => runsOf(run.scope), run.scope); // when it cannot be read, the run speaks for itself
  const others = scope.kind === "ready" ? scope.value.filter(({ id }) => id !== run.id) : [];
  const { runs, now } = useFollowedRuns(given, { others, isCancelling: outcome !== undefined });
  const latest = runs[0] ?? run;
  const state = scope.kind === "loading" ? undefined : stateOf(latest, [latest, ...others], now);
  return (
    <>
      {canCancel && (
        <CancelRun runId={run.id} run={latest} outcome={outcome} onCancelled={setOutcome} />
      )}
      <Review run={latest} state={state} canSimulate={canSimulate} />
    </>
  );
}

/** Why the run failed and what to do about it. Only support can use most reasons, so those show the run's id. */
function Failed({ run }: { run: RunReview }) {
  const intl = useIntl();
  const reason = reasonMessage(run.error_code);
  return (
    <p role="alert">
      {intl.formatMessage({ id: "forecast.failed" })}{" "}
      {reason !== undefined && <strong>{intl.formatMessage({ id: reason })}</strong>}{" "}
      {run.error_code === "history_too_short" || run.error_code === "too_many_series"
        ? intl.formatMessage({ id: `forecast.todo.${run.error_code}` })
        : intl.formatMessage({ id: "forecast.todo.again" }, { id: run.id })}
    </p>
  );
}

/** The state is unknown until the scope's other runs are read. */
interface ReviewProps {
  run: RunReview;
  state: RunState | undefined;
}

function Review({ run, state, canSimulate }: ReviewProps & { canSimulate: boolean }) {
  const intl = useIntl();
  return (
    <>
      {run.status === "failed" && <Failed run={run} />}
      <div className="grid gap-4 md:grid-cols-2">
        <Manifest run={run} state={state} />
        <Accuracy run={run} />
      </div>
      {run.status === "completed" && canSimulate && (
        <Link
          to="/inventory/simulations/new"
          search={{ run: run.id }}
          className="self-start text-accent underline"
        >
          {intl.formatMessage({ id: "simulations.ofRun" })}
        </Link>
      )}
      {run.status === "completed" && (
        <Card title={intl.formatMessage({ id: "review.export.title" })}>
          <ExportButton
            request={(format) => requestExport(run.id, format)}
            action={intl.formatMessage({ id: "review.export.action" })}
            message={errorMessage}
          />
        </Card>
      )}
      {run.projected ? (
        <SeriesView runId={run.id} />
      ) : (
        <p role="status">{intl.formatMessage({ id: "review.error.run_not_projected" })}</p>
      )}
    </>
  );
}

function Manifest({ run, state }: ReviewProps) {
  const intl = useIntl();
  const { date } = useFormat();
  const when = (value: string | null) =>
    value === null
      ? intl.formatMessage({ id: "review.manifest.never" })
      : intl.formatDate(new Date(value), {
          dateStyle: "short",
          timeStyle: "short",
        });
  const rows: [string, string][] = [
    [intl.formatMessage({ id: "review.manifest.scope" }), run.scope],
    [
      intl.formatMessage({ id: "review.runs.status" }),
      state === undefined ? "…" : intl.formatMessage({ id: stateMessage(state) }),
    ],
    [intl.formatMessage({ id: "review.manifest.snapshot" }), run.snapshot_id],
    [intl.formatMessage({ id: "review.manifest.asOf" }), date(new Date(`${run.as_of}T00:00:00`))],
    [intl.formatMessage({ id: "review.manifest.horizon" }), String(run.horizon)],
    [intl.formatMessage({ id: "review.manifest.created" }), when(run.created_at)],
    [intl.formatMessage({ id: "review.manifest.published" }), when(run.published_at)],
  ];
  return (
    <Card title={intl.formatMessage({ id: "review.manifest.title" })}>
      <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1">
        {rows.map(([term, value]) => (
          <div key={term} className="contents">
            <dt className="text-fg-muted">{term}</dt>
            <dd className="break-all">{value}</dd>
          </div>
        ))}
      </dl>
    </Card>
  );
}

function Accuracy({ run }: { run: RunReview }) {
  const intl = useIntl();
  const { number } = useFormat();
  const accuracy = run.accuracy;
  const percent = (value: number | null | undefined) =>
    value === null || value === undefined
      ? "–"
      : number(value, { style: "percent", maximumFractionDigits: 1 });
  return (
    <Card title={intl.formatMessage({ id: "review.accuracy.title" })}>
      {accuracy === null ? (
        <p>{intl.formatMessage({ id: "review.accuracy.none" })}</p>
      ) : (
        <>
          <p className="mb-2 text-fg-muted">
            {intl.formatMessage(
              { id: "review.accuracy.lag" },
              { first: accuracy.lag_first, last: accuracy.lag_last, series: accuracy.series },
            )}
          </p>
          <table className="w-full text-sm">
            <thead className="text-left text-fg-muted">
              <tr>
                <th scope="col">
                  <span className="sr-only">
                    {intl.formatMessage({ id: "review.accuracy.method" })}
                  </span>
                </th>
                <th scope="col">{intl.formatMessage({ id: "review.accuracy.error" })}</th>
                <th scope="col">{intl.formatMessage({ id: "review.accuracy.bias" })}</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <th scope="row" className="text-left font-normal">
                  {intl.formatMessage({ id: "review.accuracy.model" })}
                </th>
                <td>{percent(accuracy.wape)}</td>
                <td>{percent(accuracy.bias)}</td>
              </tr>
              <tr>
                <th scope="row" className="text-left font-normal">
                  {intl.formatMessage({ id: "review.chart.benchmark" })}
                </th>
                <td>{percent(accuracy.seasonal_naive_wape)}</td>
                <td>{percent(accuracy.seasonal_naive_bias)}</td>
              </tr>
            </tbody>
          </table>
        </>
      )}
    </Card>
  );
}

function SeriesView({ runId }: { runId: string }) {
  const intl = useIntl();
  const [typed, setTyped] = useState("");
  const [search, setSearch] = useState("");
  const [chosen, setChosen] = useState<string>();
  useEffect(() => {
    const timer = setTimeout(() => {
      setSearch(typed.trim());
    }, SEARCH_DELAY_MS);
    return () => {
      clearTimeout(timer);
    };
  }, [typed]);
  const series = usePages((cursor) => listSeries(runId, search, cursor), `${runId}\u0000${search}`);
  const selected = chosen ?? series.items[0]?.series_id;

  return (
    <div className="grid gap-4 lg:grid-cols-[18rem_1fr]">
      <Card title={intl.formatMessage({ id: "review.series.title" })}>
        <TextField
          label={intl.formatMessage({ id: "review.series.search" })}
          value={typed}
          maxLength={64}
          onChange={(event) => {
            setTyped(event.target.value);
          }}
        />
        {series.state === "failed" && (
          <p role="alert">
            {intl.formatMessage({ id: errorMessage(series.code ?? "unexpected") })}
          </p>
        )}
        {series.state === "ready" && (
          <ul
            className="mt-3 flex max-h-96 flex-col gap-1 overflow-auto"
            aria-label={intl.formatMessage({ id: "review.series.title" })}
          >
            {series.items.length === 0 && (
              <li>{intl.formatMessage({ id: "review.series.none" })}</li>
            )}
            {series.items.map((one) => (
              <li key={one.series_id}>
                <button
                  type="button"
                  aria-pressed={one.series_id === selected}
                  className="w-full rounded px-2 py-1 text-left hover:bg-surface aria-pressed:bg-surface aria-pressed:font-semibold"
                  onClick={() => {
                    setChosen(one.series_id);
                  }}
                >
                  {seriesName(one)}
                </button>
              </li>
            ))}
          </ul>
        )}
        {series.more !== undefined && (
          <Button size="sm" variant="secondary" className="mt-3" onClick={series.more}>
            {intl.formatMessage({ id: "review.more" })}
          </Button>
        )}
        {series.code !== undefined && (
          <p role="alert">{intl.formatMessage({ id: errorMessage(series.code) })}</p>
        )}
      </Card>
      {selected !== undefined && <ChartCard runId={runId} seriesId={selected} />}
    </div>
  );
}

function ChartCard({ runId, seriesId }: { runId: string; seriesId: string }) {
  const intl = useIntl();
  const chart = useLoad(() => getChart(runId, seriesId), `${runId}/${seriesId}`);
  return (
    <Card
      title={
        chart.kind === "ready"
          ? seriesName(chart.value.series)
          : intl.formatMessage({ id: "review.chart.title" })
      }
    >
      {chart.kind === "loading" && (
        <p role="status">{intl.formatMessage({ id: "review.loading" })}</p>
      )}
      {chart.kind === "failed" && (
        <p role="alert">{intl.formatMessage({ id: errorMessage(chart.code) })}</p>
      )}
      {chart.kind === "ready" && (
        <Suspense fallback={<p role="status">{intl.formatMessage({ id: "review.loading" })}</p>}>
          <SeriesChart chart={chart.value} />
        </Suspense>
      )}
    </Card>
  );
}
