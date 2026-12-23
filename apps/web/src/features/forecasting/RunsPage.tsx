import { Link } from "@tanstack/react-router";
import { useIntl } from "react-intl";

import { Badge, Button, Card } from "../../design-system";
import { useFormat } from "../../lib/format";
import { listRuns } from "./api";
import { errorMessage, statusMessage } from "./messages";
import { usePages } from "../../lib/usePages";

/** The tenant's forecast runs, newest first; each opens its review. */
export function RunsPage() {
  const intl = useIntl();
  const { date } = useFormat();
  const runs = usePages((cursor) => listRuns(cursor), "runs");

  return (
    <div className="flex max-w-5xl flex-col gap-4">
      <h1 className="text-2xl font-semibold">{intl.formatMessage({ id: "review.runs.title" })}</h1>
      {runs.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "review.loading" })}</p>
      )}
      {runs.state === "failed" && (
        <p role="alert">{intl.formatMessage({ id: errorMessage(runs.code ?? "unexpected") })}</p>
      )}
      {runs.state === "ready" && runs.items.length === 0 && (
        <p>{intl.formatMessage({ id: "review.runs.empty" })}</p>
      )}
      {runs.state === "ready" && runs.items.length > 0 && (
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
              {runs.items.map((run) => (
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
                  <td>{date(new Date(`${run.as_of}T00:00:00`))}</td>
                  <td>
                    <Badge tone={run.published_at === null ? "neutral" : "success"}>
                      {intl.formatMessage({
                        id:
                          run.published_at === null
                            ? "review.runs.notPublished"
                            : "review.runs.published",
                      })}
                    </Badge>{" "}
                    {intl.formatMessage({ id: statusMessage(run.status) })}
                  </td>
                  <td>{date(new Date(run.created_at))}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {runs.more !== undefined && (
            <Button size="sm" variant="secondary" className="mt-3" onClick={runs.more}>
              {intl.formatMessage({ id: "review.more" })}
            </Button>
          )}
          {runs.code !== undefined && (
            <p role="alert">{intl.formatMessage({ id: errorMessage(runs.code) })}</p>
          )}
        </Card>
      )}
    </div>
  );
}
