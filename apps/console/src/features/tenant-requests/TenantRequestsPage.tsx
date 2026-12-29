/** Every request for a tenant that goes on or ended in the last 90 days, the newest first. */
import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { useIntl } from "react-intl";
import { Button, cx, focusRing } from "@horizon/web-kit/design-system";
import { Failure, MoreButton, useFormat, usePages } from "@horizon/web-kit/lib";

import { useConsole } from "../../auth/SignIn";
import { readError } from "../tenants/words";
import { listRequests } from "./api";
import { RequestState } from "./words";

const COLUMNS = [
  "tenants.slug",
  "tenants.name",
  "tenants.status",
  "tenantRequests.requestedAt",
] as const;

export function TenantRequestsPage() {
  const intl = useIntl();
  const { api } = useConsole();
  const { date } = useFormat();
  const [round, setRound] = useState(0);
  const pages = usePages((cursor) => listRequests(api, cursor), String(round));
  return (
    <div className="flex max-w-5xl flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-semibold">
          {intl.formatMessage({ id: "tenantRequests.title" })}
        </h1>
        <Button asChild>
          <Link to="/tenant-requests/new">{intl.formatMessage({ id: "tenantRequests.new" })}</Link>
        </Button>
      </div>
      <p className="text-fg-muted">{intl.formatMessage({ id: "tenantRequests.kept" })}</p>
      {pages.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {pages.state === "failed" && (
        <Failure
          code={pages.code ?? "unexpected"}
          message={readError}
          onRetry={() => {
            setRound((before) => before + 1);
          }}
        />
      )}
      {pages.state === "ready" && pages.items.length === 0 && (
        <p role="status">{intl.formatMessage({ id: "tenantRequests.empty" })}</p>
      )}
      {pages.items.length > 0 && (
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <caption className="sr-only">
              {intl.formatMessage({ id: "tenantRequests.title" })}
            </caption>
            <thead className="text-left text-fg-muted">
              <tr>
                {COLUMNS.map((id) => (
                  <th key={id} scope="col" className="py-2 pr-3">
                    {intl.formatMessage({ id })}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {pages.items.map((one) => (
                <tr key={one.id} className="border-t border-line-subtle">
                  <th scope="row" className="py-2 pr-3 text-left font-medium wrap-anywhere">
                    <Link
                      to="/tenant-requests/$requestId"
                      params={{ requestId: one.id }}
                      className={cx("rounded-control text-accent underline", focusRing)}
                    >
                      {one.slug}
                    </Link>
                  </th>
                  <td className="py-2 pr-3 wrap-anywhere">{one.name}</td>
                  <td className="py-2 pr-3">
                    <RequestState state={one.state} />
                  </td>
                  <td className="py-2 whitespace-nowrap">{date(new Date(one.requested_at))}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <MoreButton pages={pages} message={readError} />
    </div>
  );
}
