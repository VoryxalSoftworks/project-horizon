import { useIntl } from "react-intl";
import { ForecastLines } from "@horizon/web-kit/forecast";

import { listCopyLines, type Copy } from "./api";
import { forecastOf } from "./copies";
import { supplierError } from "./messages";

/** The numbers of a copy, in the table that the supplier has, and what the plan lacks of them. */
export function CopyLines({ copy }: { copy: Copy }) {
  const intl = useIntl();
  const forecast = forecastOf(copy);
  if (forecast === undefined) return null;
  const gone = <p>{intl.formatMessage({ id: "suppliers.copy.deleted" })}</p>;
  if (copy.lines_deleted_at !== null) return gone;
  return (
    <div className="flex flex-col gap-3">
      <Missing words="suppliers.copy.missing" codes={copy.missing ?? []} />
      <Missing words="suppliers.copy.missingLocations" codes={copy.missing_locations ?? []} />
      <ForecastLines
        key={copy.id}
        forecast={forecast}
        list={(cursor) => listCopyLines(copy.id, cursor)}
        errorText={supplierError}
        gone={gone}
      />
    </div>
  );
}

const SHOWN = 20;

function Missing({
  words,
  codes,
}: {
  words: "suppliers.copy.missing" | "suppliers.copy.missingLocations";
  codes: readonly string[];
}) {
  const intl = useIntl();
  if (codes.length === 0) return null;
  return (
    <p className="font-medium wrap-anywhere text-warning">
      {intl.formatMessage(
        { id: words },
        {
          count: codes.length,
          codes: codes.slice(0, SHOWN).join(", "),
          more: Math.max(0, codes.length - SHOWN),
        },
      )}
    </p>
  );
}
