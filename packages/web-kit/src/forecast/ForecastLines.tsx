import { useState, type ReactNode } from "react";
import { useIntl } from "react-intl";

import { Button } from "../design-system";
import { Failure, useFormat, usePages, type MessageId, type Page } from "../lib";
import { PAGE, type Forecast, type Line } from "./forecast";
import { ForecastTable } from "./ForecastTable";

/**
 * The lines of a forecast, a page at a time: a page takes the place of the one before, so that the browser never draws
 * more than `PAGE` rows, however long the forecast is.
 */
export function ForecastLines({
  forecast,
  list,
  errorText,
  gone,
}: {
  forecast: Forecast;
  /** Reads `PAGE` lines from a cursor on. */
  list: (cursor?: string) => Promise<Page<Line>>;
  /** The app's words for a code of its API. */
  errorText: (code: string) => MessageId;
  /** In the place of the table, when the service gives fewer lines than the forecast has. */
  gone: ReactNode;
}) {
  const intl = useIntl();
  const { number } = useFormat();
  const [round, setRound] = useState(0);
  const [wanted, setWanted] = useState(0);
  const pages = usePages(list, String(round));
  const { items, more, loadingMore, code } = pages;

  if (pages.state === "loading")
    return <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>;
  if (pages.state === "failed")
    return (
      <Failure
        code={code ?? "unexpected"}
        message={errorText}
        onRetry={() => {
          setRound(round + 1);
        }}
      />
    );
  // None of its items was in the customer's plan.
  if (forecast.lines === 0) return <p>{intl.formatMessage({ id: "lines.none" })}</p>;
  // The service gives no line of a forecast that was replaced or withdrawn, or to whom may read it no more, also
  // between two pages.
  if (more === undefined && !loadingMore && items.length < forecast.lines) return gone;

  // The page asked for, once it is here; until then the one before it stays.
  const page = Math.min(wanted, Math.ceil(items.length / PAGE) - 1);
  const first = page * PAGE;
  const rows = items.slice(first, first + PAGE);
  const last = first + rows.length;
  const isFirst = page === 0;
  const isLast = last >= forecast.lines;

  const next = () => {
    if (isLast || loadingMore) return;
    setWanted(page + 1);
    if (last >= items.length) more?.();
  };
  const previous = () => {
    if (!isFirst) setWanted(page - 1);
  };

  return (
    <div className="flex flex-col gap-3">
      <ForecastTable key={page} forecast={forecast} lines={rows} />
      <div className="flex flex-wrap items-center gap-3">
        {/* Never disabled, which would take the focus from a keyboard that reached the first or the last page. */}
        <Button size="sm" variant="secondary" aria-disabled={isFirst} onClick={previous}>
          {intl.formatMessage({ id: "lines.previous" })}
        </Button>
        <Button size="sm" variant="secondary" aria-disabled={isLast || loadingMore} onClick={next}>
          {intl.formatMessage({ id: loadingMore ? "common.loading" : "lines.next" })}
        </Button>
        <p role="status" className="text-sm text-fg-muted">
          {intl.formatMessage(
            { id: "lines.shown" },
            { first: number(first + 1), last: number(last), all: number(forecast.lines) },
          )}
        </p>
        {code !== undefined && <p role="alert">{intl.formatMessage({ id: errorText(code) })}</p>}
      </div>
    </div>
  );
}
