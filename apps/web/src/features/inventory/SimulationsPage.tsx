import { Link } from "@tanstack/react-router";
import { useRef, useState } from "react";
import { useIntl } from "react-intl";
import { Button, Card } from "@horizon/web-kit/design-system";
import { Failure, MoreButton, usePages } from "@horizon/web-kit/lib";

import { useAccount } from "../../auth/AuthProvider";
import { simulationError, simulationFailure } from "./messages";
import { listSimulations } from "./simulations";
import { scopeWords, StatusBadge } from "./SimulationWords";
import { useSimulation } from "./useSimulation";

const COLUMNS = ["made", "by", "policies", "scope", "status"] as const;

/** Earlier simulations of inventory policies, the newest first. The one that runs updates by itself. */
export function SimulationsPage({ canAsk }: { canAsk: boolean }) {
  const intl = useIntl();
  const { me } = useAccount();
  const [attempt, setAttempt] = useState(0);
  const heading = useRef<HTMLHeadingElement>(null);
  const pages = usePages(listSimulations, String(attempt));
  const running = pages.items.find(({ status }) => status === "running"); // one at a time
  const { value: now, code, stopped, refresh } = useSimulation(running?.id);
  const title = intl.formatMessage({ id: "simulations.title" });
  return (
    <div className="flex max-w-6xl flex-col gap-4">
      <Link to="/inventory" className="text-sm text-accent underline">
        {intl.formatMessage({ id: "simulations.toInventory" })}
      </Link>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 ref={heading} tabIndex={-1} className="text-2xl font-semibold focus:outline-none">
          {title}
        </h1>
        {canAsk && (
          <Link to="/inventory/simulations/new" className="text-accent underline">
            {intl.formatMessage({ id: "simulations.new" })}
          </Link>
        )}
      </div>
      <p className="text-fg-muted">{intl.formatMessage({ id: "simulations.about" })}</p>
      {pages.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {pages.state === "failed" && (
        <Failure
          code={pages.code ?? "unexpected"}
          message={simulationError}
          onRetry={() => {
            setAttempt((before) => before + 1);
            heading.current?.focus(); // the button that asked for it goes
          }}
        />
      )}
      {pages.state === "ready" && pages.items.length === 0 && (
        <p>{intl.formatMessage({ id: "simulations.none" })}</p>
      )}
      {pages.items.length > 0 && (
        <Card>
          <div className="overflow-x-auto">
            <table aria-label={title} className="w-full text-sm">
              <thead className="text-left text-fg-muted">
                <tr>
                  {COLUMNS.map((name) => (
                    <th key={name} scope="col" className="pr-3">
                      {intl.formatMessage({ id: `simulations.column.${name}` })}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {pages.items.map((row) => {
                  const one = now?.id === row.id ? now : row;
                  return (
                    <tr key={one.id} className="border-t border-line-subtle align-top">
                      <th scope="row" className="py-2 pr-3 text-left font-normal tabular-nums">
                        <Link
                          to="/inventory/simulations/$simulationId"
                          params={{ simulationId: one.id }}
                          className="text-accent underline"
                        >
                          {intl.formatDate(one.created_at, {
                            dateStyle: "short",
                            timeStyle: "medium",
                          })}
                        </Link>
                      </th>
                      <td className="py-2 pr-3">
                        {intl.formatMessage({
                          id:
                            one.created_by === me.user_id
                              ? "planning.edits.you"
                              : "planning.edits.other",
                        })}
                      </td>
                      <td className="py-2 pr-3 wrap-anywhere">
                        {intl.formatList(one.policies.map(({ name }) => name))}
                      </td>
                      <td className="py-2 pr-3 wrap-anywhere">{scopeWords(intl, one.scope)}</td>
                      <td className="py-2">
                        <StatusBadge status={one.status} />
                        {one.error_code !== null && (
                          <p className="mt-1 text-fg-muted">
                            {intl.formatMessage({ id: simulationFailure(one.error_code) })}
                          </p>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          {/* Always there, so that a screen reader is told when it gets words. */}
          <p role="status" className={stopped ? "mt-3" : undefined}>
            {stopped &&
              intl.formatMessage({
                id: code === undefined ? "simulations.late" : simulationError(code),
              })}
          </p>
          {stopped && (
            <Button
              size="sm"
              variant="secondary"
              className="mt-2"
              onClick={() => {
                refresh();
                heading.current?.focus(); // the button goes once the answer is here
              }}
            >
              {intl.formatMessage({ id: "data.upload.refresh" })}
            </Button>
          )}
          <MoreButton pages={pages} message={simulationError} />
        </Card>
      )}
    </div>
  );
}
