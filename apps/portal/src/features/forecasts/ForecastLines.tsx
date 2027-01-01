import { Link } from "@tanstack/react-router";
import { useLayoutEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";
import { Button, cx, focusRing } from "@horizon/web-kit/design-system";
import { Failure, useFormat, usePages } from "@horizon/web-kit/lib";

import { usePortal } from "../../auth/SignIn";
import { errorText } from "../../i18n/locales";
import type { Forecast } from "../customers/api";
import { listLines, PAGE } from "./api";
import { ForecastTable } from "./ForecastTable";

/**
 * The lines of a forecast, a page at a time: a page takes the place of the one before, so that the browser never draws
 * more than `PAGE` rows, however long the forecast is.
 */
export function ForecastLines({
  customerId,
  forecast,
}: {
  customerId: string;
  forecast: Forecast;
}) {
  const intl = useIntl();
  const { number } = useFormat();
  const { api } = usePortal();
  const [round, setRound] = useState(0);
  const [wanted, setWanted] = useState(0);
  const pages = usePages(
    (cursor) => listLines(api, customerId, forecast.id, cursor),
    String(round),
  );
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
  if (more === undefined && !loadingMore && items.length < forecast.lines)
    return <NoLongerSent customerId={customerId} />;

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

/** In the place of the table, whose numbers hold no more. It takes the focus, whose button is gone. */
function NoLongerSent({ customerId }: { customerId: string }) {
  const intl = useIntl();
  const words = useRef<HTMLParagraphElement>(null);
  useLayoutEffect(() => {
    words.current?.focus();
  }, []);
  return (
    <div className="flex flex-col items-start gap-3">
      <p ref={words} role="alert" tabIndex={-1} className="focus:outline-none">
        {intl.formatMessage({ id: "lines.gone" })}
      </p>
      <Link
        to="/customers/$customerId"
        params={{ customerId }}
        activeOptions={{ exact: true }}
        className={cx("rounded-control text-accent underline", focusRing)}
      >
        {intl.formatMessage({ id: "lines.goneBack" })}
      </Link>
    </div>
  );
}
