/**
 * Numbers, dates and money in the user's locale (10-frontend §5): `1.234,56` and `31/12/2026` in
 * pt-BR. Screens format through `useFormat()`, never with `toFixed` or hand-built strings.
 */
import { useMemo } from "react";
import { useIntl, type IntlShape } from "react-intl";

/** Currency when a screen names none. A tenant or measure currency arrives with those screens. */
export const DEFAULT_CURRENCY = "BRL";

export function formatters(intl: IntlShape) {
  return {
    number: (value: number, options?: Parameters<IntlShape["formatNumber"]>[1]) =>
      intl.formatNumber(value, options),
    date: (value: Date | number) =>
      intl.formatDate(value, { day: "2-digit", month: "2-digit", year: "numeric" }),
    /** A day of the API, "2026-12-31": the same day wherever the browser is. */
    day: (value: string) =>
      intl.formatDate(`${value}T00:00:00Z`, {
        day: "2-digit",
        month: "2-digit",
        year: "numeric",
        timeZone: "UTC",
      }),
    /** The month a day of the API is in, "jan. de 2026". */
    month: (value: string) =>
      intl.formatDate(`${value}T00:00:00Z`, { month: "short", year: "numeric", timeZone: "UTC" }),
    currency: (value: number, currency: string = DEFAULT_CURRENCY) =>
      intl.formatNumber(value, { style: "currency", currency }),
  };
}

export type Formatters = ReturnType<typeof formatters>;

/** The formatters for the current locale. */
export function useFormat(): Formatters {
  const intl = useIntl();
  return useMemo(() => formatters(intl), [intl]);
}
