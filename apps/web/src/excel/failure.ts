import type { IntlShape } from "react-intl";
import { ApiError } from "@horizon/web-kit/lib";

import { errorMessage } from "../features/planning/messages";
import { TooMuch } from "./reading";
import { MAX_NUMBERS, MAX_ROWS } from "./snapshot";

/** Why something with a plan and a sheet did not work: the API said no, or Excel did. */
export function failureOf(intl: IntlShape, error: unknown): string {
  if (error instanceof ApiError) return intl.formatMessage({ id: errorMessage(error.code) });
  if (error instanceof TooMuch)
    return intl.formatMessage({ id: "excel.tooMuch" }, { rows: MAX_ROWS, numbers: MAX_NUMBERS });
  return intl.formatMessage({ id: "excel.failed" });
}
