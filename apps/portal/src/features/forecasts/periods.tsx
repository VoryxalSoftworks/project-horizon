/** The periods of a forecast: days of the API, the same wherever the browser is. */
import { useIntl } from "react-intl";

const DAY = 24 * 60 * 60 * 1000;
const at = (day: string) => new Date(`${day}T00:00:00Z`);

/** From a day to the one before `until`, as the reader's language writes it: "4 – 10 de jan. de 2027". */
export function PeriodRange({ from, until }: { from: string | undefined; until: string }) {
  const intl = useIntl();
  if (from === undefined) return null;
  return intl.formatDateTimeRange(at(from), new Date(at(until).getTime() - DAY), {
    day: "numeric",
    month: "short",
    year: "numeric",
    timeZone: "UTC",
  });
}
