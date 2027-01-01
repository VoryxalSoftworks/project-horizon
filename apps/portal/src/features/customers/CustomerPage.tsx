import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { useIntl } from "react-intl";
import { Card, cx, focusRing } from "@horizon/web-kit/design-system";
import { PeriodRange } from "@horizon/web-kit/forecast";
import { Failure, useFormat, useLoad } from "@horizon/web-kit/lib";

import { usePortal } from "../../auth/SignIn";
import { errorText } from "../../i18n/locales";
import { usePageTitle } from "../../i18n/usePageTitle";
import { readSent, type Forecast } from "./api";
import { Invitation } from "./Invitation";

/** What one customer sent, the newest first; or its invitation, while that waits. */
export function CustomerPage({ id }: { id: string }) {
  usePageTitle("forecasts.title");
  const intl = useIntl();
  const { api } = usePortal();
  const [round, setRound] = useState(0);
  const loaded = useLoad(() => readSent(api, id), String(round));
  const again = () => {
    setRound(round + 1);
  };
  return (
    <div className="flex max-w-3xl flex-col gap-4">
      <Link
        to="/"
        activeOptions={{ exact: true }}
        className={cx("self-start rounded-control text-accent underline", focusRing)}
      >
        {intl.formatMessage({ id: "customers.back" })}
      </Link>
      {loaded.kind === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {loaded.kind === "failed" && (
        <Failure code={loaded.code} message={errorText} onRetry={again} />
      )}
      {loaded.kind === "ready" && (
        <>
          <h1 className="text-2xl font-semibold">{loaded.value.customer.customer}</h1>
          {!loaded.value.customer.accepted ? (
            <Card>
              <Invitation
                customer={loaded.value.customer}
                onAccepted={() => {
                  // The button goes away on the same address: the keyboard goes on from the page, as after a link.
                  document.getElementById("main")?.focus();
                  again();
                }}
              />
            </Card>
          ) : (
            <section aria-labelledby="sent" className="flex flex-col gap-3">
              <h2 id="sent" className="text-lg font-semibold">
                {intl.formatMessage({ id: "forecasts.title" })}
              </h2>
              {loaded.value.forecasts.length === 0 ? (
                <p>{intl.formatMessage({ id: "forecasts.none" })}</p>
              ) : (
                <ul className="flex flex-col gap-3">
                  {loaded.value.forecasts.map((forecast) => (
                    <li key={forecast.id}>
                      <Sent customerId={id} forecast={forecast} />
                    </li>
                  ))}
                </ul>
              )}
            </section>
          )}
        </>
      )}
    </div>
  );
}

function Sent({ customerId, forecast }: { customerId: string; forecast: Forecast }) {
  const intl = useIntl();
  const { date, number } = useFormat();
  return (
    <div className="flex flex-col gap-1 rounded-card border border-line-subtle bg-surface-raised p-5">
      <Link
        to="/customers/$customerId/forecasts/$forecastId"
        params={{ customerId, forecastId: forecast.id }}
        className={cx("self-start rounded-control font-semibold text-accent underline", focusRing)}
      >
        {forecast.name}
      </Link>
      <p className="text-sm">
        <PeriodRange from={forecast.periods[0]} until={forecast.until} />
      </p>
      <p className="text-sm text-fg-muted">
        {intl.formatMessage(
          { id: "forecasts.sent" },
          {
            day: date(new Date(forecast.sent_at)),
            lines: forecast.lines,
            count: number(forecast.lines),
          },
        )}
      </p>
    </div>
  );
}
