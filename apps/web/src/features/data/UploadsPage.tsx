import { Link } from "@tanstack/react-router";
import { useIntl } from "react-intl";

import { Badge, Button, Card } from "../../design-system";
import { useFormat } from "../../lib/format";
import { usePages } from "../../lib/usePages";
import { listUploads } from "./api";
import { datasetName, errorMessage, statusName, statusOf, statusTone } from "./messages";

/** The tenant's uploads, newest first; each opens at the step it is at. */
export function UploadsPage({ canIngest }: { canIngest: boolean }) {
  const intl = useIntl();
  const { date } = useFormat();
  const uploads = usePages((cursor) => listUploads(cursor), "uploads");

  return (
    <div className="flex max-w-5xl flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-semibold">
          {intl.formatMessage({ id: "data.uploads.title" })}
        </h1>
        {canIngest && (
          <Button asChild>
            <Link to="/data/uploads/new">{intl.formatMessage({ id: "data.uploads.new" })}</Link>
          </Button>
        )}
      </div>
      {uploads.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "data.loading" })}</p>
      )}
      {uploads.state === "failed" && (
        <p role="alert">{intl.formatMessage({ id: errorMessage(uploads.code ?? "unexpected") })}</p>
      )}
      {uploads.state === "ready" && uploads.items.length === 0 && (
        <p>{intl.formatMessage({ id: "data.uploads.empty" })}</p>
      )}
      {uploads.state === "ready" && uploads.items.length > 0 && (
        <Card>
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="text-left text-fg-muted">
                <tr>
                  <th scope="col">{intl.formatMessage({ id: "data.uploads.file" })}</th>
                  <th scope="col">{intl.formatMessage({ id: "data.uploads.dataset" })}</th>
                  <th scope="col">{intl.formatMessage({ id: "data.uploads.status" })}</th>
                  <th scope="col">{intl.formatMessage({ id: "data.uploads.created" })}</th>
                </tr>
              </thead>
              <tbody>
                {uploads.items.map((upload) => (
                  <tr key={upload.id} className="border-t border-line-subtle">
                    <th scope="row" className="py-2 pr-3 text-left font-normal break-all">
                      <Link
                        to="/data/uploads/$uploadId"
                        params={{ uploadId: upload.id }}
                        className="text-accent underline"
                      >
                        {upload.filename}
                      </Link>
                    </th>
                    <td>
                      {upload.batch === null
                        ? intl.formatMessage({ id: "data.uploads.noDataset" })
                        : datasetName(intl, upload.batch.dataset)}
                    </td>
                    <td>
                      <Badge tone={statusTone(statusOf(upload))}>
                        {statusName(intl, statusOf(upload))}
                      </Badge>
                    </td>
                    <td>{date(new Date(upload.created_at))}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {uploads.more !== undefined && (
            <Button size="sm" variant="secondary" className="mt-3" onClick={uploads.more}>
              {intl.formatMessage({ id: "data.more" })}
            </Button>
          )}
          {uploads.code !== undefined && (
            <p role="alert">{intl.formatMessage({ id: errorMessage(uploads.code) })}</p>
          )}
        </Card>
      )}
    </div>
  );
}
