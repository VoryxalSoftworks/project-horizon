import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { useIntl } from "react-intl";
import { cx, focusRing } from "@horizon/web-kit/design-system";
import { ForecastLines, PeriodRange } from "@horizon/web-kit/forecast";
import { Failure, useFormat, useLoad } from "@horizon/web-kit/lib";

import { usePortal } from "../../auth/SignIn";
import { errorText } from "../../i18n/locales";
import { usePageTitle } from "../../i18n/usePageTitle";
import { listLines, openForecast } from "./api";
import { NoLongerSent } from "./NoLongerSent";

/** One forecast that a customer sent: what it is, and its numbers. */
export function ForecastPage({ customerId, id }: { customerId: string; id: string }) {
  usePageTitle("forecast.title");
  const intl = useIntl();
  const { date } = useFormat();
  const { api } = usePortal();
  const [round, setRound] = useState(0);
  const loaded = useLoad(() => openForecast(api, customerId, id), String(round));
  return (
    <div className="flex flex-col gap-4">
      <Link
        to="/customers/$customerId"
        params={{ customerId }}
        activeOptions={{ exact: true }}
        className={cx("self-start rounded-control text-accent underline", focusRing)}
      >
        {intl.formatMessage({ id: "forecasts.back" })}
      </Link>
      {loaded.kind === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {loaded.kind === "failed" && (
        <Failure
          code={loaded.code}
          message={errorText}
          onRetry={() => {
            setRound(round + 1);
          }}
        />
      )}
      {loaded.kind === "ready" && (
        <>
          <header className="flex flex-col gap-1">
            <h1 className="text-2xl font-semibold">{loaded.value.forecast.name}</h1>
            <p>
              {loaded.value.customer.customer}
              {" · "}
              <PeriodRange
                from={loaded.value.forecast.periods[0]}
                until={loaded.value.forecast.until}
              />
            </p>
            <p className="text-sm text-fg-muted">
              {intl.formatMessage(
                { id: "forecast.dates" },
                {
                  sent: date(new Date(loaded.value.forecast.sent_at)),
                  published: date(new Date(loaded.value.forecast.plan_published_at)),
                },
              )}
            </p>
          </header>
          <ForecastLines
            forecast={loaded.value.forecast}
            list={(cursor) => listLines(api, customerId, id, cursor)}
            errorText={errorText}
            gone={<NoLongerSent customerId={customerId} />}
          />
        </>
      )}
    </div>
  );
}
