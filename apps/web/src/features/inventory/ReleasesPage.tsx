import { Link } from "@tanstack/react-router";
import { useRef, useState } from "react";
import { useIntl } from "react-intl";

import { useAccount } from "../../auth/AuthProvider";
import { Card } from "../../design-system";
import { ExportButton } from "../../lib/ExportButton";
import { Failure } from "../../lib/Failure";
import { useFormat } from "../../lib/format";
import { MoreButton } from "../../lib/MoreButton";
import { usePages } from "../../lib/usePages";
import { purchaseError } from "./messages";
import { listReleases, requestReleaseExport } from "./purchases";

const COLUMNS = ["made", "by", "lines", "file"] as const;

/** What was released to the ERP, the newest first, each with its file. */
export function ReleasesPage() {
  const intl = useIntl();
  const { number } = useFormat();
  const { me } = useAccount();
  const [attempt, setAttempt] = useState(0);
  const heading = useRef<HTMLHeadingElement>(null);
  const pages = usePages(listReleases, String(attempt));
  return (
    <div className="flex max-w-6xl flex-col gap-4">
      <h1 ref={heading} tabIndex={-1} className="text-2xl font-semibold focus:outline-none">
        {intl.formatMessage({ id: "purchases.releases.title" })}
      </h1>
      <p className="text-fg-muted">
        {intl.formatMessage({ id: "purchases.releases.about" })}{" "}
        <Link to="/purchases" search={{ state: "accepted" }} className="text-accent underline">
          {intl.formatMessage({ id: "purchases.releases.toAccepted" })}
        </Link>
      </p>
      {pages.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {pages.state === "failed" && (
        <Failure
          code={pages.code ?? "unexpected"}
          message={purchaseError}
          onRetry={() => {
            setAttempt((before) => before + 1);
            heading.current?.focus();
          }}
        />
      )}
      {pages.state === "ready" && pages.items.length === 0 && (
        <p>{intl.formatMessage({ id: "purchases.releases.none" })}</p>
      )}
      {pages.items.length > 0 && (
        <Card>
          <div className="overflow-x-auto">
            <table
              aria-label={intl.formatMessage({ id: "purchases.releases.title" })}
              className="w-full text-sm"
            >
              <thead className="text-left text-fg-muted">
                <tr>
                  {COLUMNS.map((name) => (
                    <th
                      key={name}
                      scope="col"
                      className={name === "lines" ? "pr-6 text-right" : "pr-3"}
                    >
                      {intl.formatMessage({ id: `purchases.releases.${name}` })}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {pages.items.map(({ id, created_at, created_by, lines }) => {
                  const made = intl.formatDate(created_at, {
                    dateStyle: "short",
                    timeStyle: "medium",
                  });
                  return (
                    <tr key={id} className="border-t border-line-subtle align-top">
                      <th scope="row" className="py-2 pr-3 text-left font-normal tabular-nums">
                        {made}
                      </th>
                      <td className="py-2 pr-3">
                        {intl.formatMessage({
                          id:
                            created_by === me.user_id
                              ? "planning.edits.you"
                              : "planning.edits.other",
                        })}
                      </td>
                      <td className="py-2 pr-6 text-right tabular-nums">{number(lines)}</td>
                      <td className="py-2">
                        <ExportButton
                          request={(format) => requestReleaseExport(id, format)}
                          action={intl.formatMessage({ id: "purchases.releases.download" })}
                          of={intl.formatMessage({ id: "purchases.releases.of" }, { made })}
                          message={purchaseError}
                        />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          <MoreButton pages={pages} message={purchaseError} />
        </Card>
      )}
    </div>
  );
}
