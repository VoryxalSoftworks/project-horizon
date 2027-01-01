import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { useIntl } from "react-intl";
import { Badge, Card } from "@horizon/web-kit/design-system";
import { Failure, MoreButton, useFormat, usePages } from "@horizon/web-kit/lib";

import { listRuns } from "./api";
import { CancelRun, type Cancelled } from "./CancelRun";
import { errorMessage, reasonMessage, stateMessage, stateTone } from "./messages";
import { stateOf } from "./state";
import { useFollowedRuns } from "./useFollowedRuns";

/** After this long without a run that was asked for, the page says that it has not started. */
export const LATE_MS = 2 * 60_000;

export interface RunsPageProps {
  /** The run the user has just started, which the API may not have yet. */
  started?: string;
  startedAt?: number;
  canStart: boolean;
}

/** The tenant's forecast runs, newest first; each opens its review. Those under way update by themselves. */
export function RunsPage({ started, startedAt, canStart }: RunsPageProps) {
  const intl = useIntl();
  const { day, date } = useFormat();
  const [attempt, setAttempt] = useState(0);
  const pages = usePages((cursor) => listRuns(cursor), String(attempt));
  const [cancelled, setCancelled] = useState<{ id: string; outcome: Cancelled }>();
  const outcome = cancelled?.id === started ? cancelled?.outcome : undefined;
  const { runs, asked, now, waited } = useFollowedRuns(pages.items, {
    askedId: started,
    askedAt: startedAt,
    isCancelling: outcome !== undefined,
  });

  const isCancelSaid = outcome !== undefined && asked?.status !== "failed";
  const askedReason = reasonMessage(asked?.error_code ?? null);

  return (
    <div className="flex max-w-5xl flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-semibold">
          {intl.formatMessage({ id: "review.runs.title" })}
        </h1>
        {canStart && (
          <Link to="/forecast-runs/new" className="text-accent underline">
            {intl.formatMessage({ id: "forecast.new.title" })}
          </Link>
        )}
      </div>
      {started !== undefined && pages.state !== "loading" && !isCancelSaid && (
        <p role="status">
          {asked !== undefined
            ? intl.formatMessage(
                { id: "forecast.started" },
                { state: stateOf(asked, runs, now), day: day(asked.as_of) },
              )
            : intl.formatMessage({
                id: waited < LATE_MS ? "forecast.asked" : "forecast.askedLongAgo",
              })}{" "}
          {askedReason !== undefined && intl.formatMessage({ id: askedReason })}
        </p>
      )}
      {started !== undefined && pages.state !== "loading" && canStart && (
        <CancelRun
          key={started}
          runId={started}
          run={asked}
          outcome={outcome}
          onCancelled={(answer) => {
            setCancelled({ id: started, outcome: answer });
          }}
        />
      )}
      {pages.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "review.loading" })}</p>
      )}
      {pages.state === "failed" && (
        <Failure
          code={pages.code ?? "unexpected"}
          message={errorMessage}
          onRetry={() => {
            setAttempt((before) => before + 1);
          }}
        />
      )}
      {pages.state === "ready" && runs.length === 0 && started === undefined && (
        <p>{intl.formatMessage({ id: "review.runs.empty" })}</p>
      )}
      {runs.length > 0 && (
        <Card>
          <table className="w-full text-sm">
            <thead className="text-left text-fg-muted">
              <tr>
                <th scope="col">{intl.formatMessage({ id: "review.manifest.scope" })}</th>
                <th scope="col">{intl.formatMessage({ id: "review.manifest.asOf" })}</th>
                <th scope="col">{intl.formatMessage({ id: "review.runs.status" })}</th>
                <th scope="col">{intl.formatMessage({ id: "review.manifest.created" })}</th>
              </tr>
            </thead>
            <tbody>
              {runs.map((run) => {
                const state = stateOf(run, runs, now);
                const reason = reasonMessage(run.error_code);
                return (
                  <tr key={run.id} className="border-t border-line-subtle">
                    <th scope="row" className="py-2 text-left font-normal">
                      <Link
                        to="/forecast-runs/$runId"
                        params={{ runId: run.id }}
                        className="text-accent underline"
                      >
                        {run.scope}
                      </Link>
                    </th>
                    <td>{day(run.as_of)}</td>
                    <td>
                      <Badge tone={stateTone(state)}>
                        {intl.formatMessage({ id: stateMessage(state) })}
                      </Badge>
                      {reason !== undefined && (
                        <p className="mt-1 text-fg-muted">{intl.formatMessage({ id: reason })}</p>
                      )}
                    </td>
                    <td>{date(new Date(run.created_at))}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          <MoreButton pages={{ ...pages, items: runs }} message={errorMessage} />
        </Card>
      )}
    </div>
  );
}
