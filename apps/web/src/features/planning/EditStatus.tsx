import { useIntl } from "react-intl";

import { Button } from "../../design-system";
import { errorMessage, refusalMessage } from "./messages";
import type { Edits } from "./useEdits";
import type { GridState } from "./useGrid";

export interface EditStatusProps {
  edits: Edits;
  /** The edits made on this page, by `seq`. */
  made: number[];
  grid: Pick<GridState, "seq" | "refresh" | "refreshCode">;
  /** An edit ended that the grid's numbers do not have yet. */
  behind: boolean;
}

/** Where the edits are: being applied, in the numbers, or refused. In the page from the start, so that a screen reader
 * says each change. */
export function EditStatus({ edits, made, grid, behind }: EditStatusProps) {
  const intl = useIntl();
  const mine = edits.pages.items.filter((edit) => made.includes(edit.seq));
  const last = mine[0];
  const status = edits.stopped
    ? "planning.edits.isSlow"
    : edits.pending
      ? "planning.edits.isPending"
      : behind && grid.refreshCode === undefined
        ? "planning.edits.isReading"
        : last?.status === "applied"
          ? last.operation === "undo"
            ? "planning.edits.isUndone"
            : "planning.edits.isApplied"
          : undefined;
  return (
    <>
      <p role="status" className="text-sm font-medium empty:sr-only">
        {status !== undefined && intl.formatMessage({ id: status })}
      </p>
      {edits.stopped && (
        <Button size="sm" variant="secondary" className="self-start" onClick={edits.look}>
          {intl.formatMessage({ id: "planning.edits.look" })}
        </Button>
      )}
      {mine
        .filter((edit) => edit.status === "failed")
        .map((edit) => (
          <p key={edit.id} role="alert" className="text-sm font-medium text-danger">
            {intl.formatMessage({ id: "planning.edits.isRefused" }, { seq: edit.seq })}{" "}
            {intl.formatMessage({ id: refusalMessage(edit.error_code) })}
          </p>
        ))}
      {behind && grid.refreshCode !== undefined && (
        <div className="flex flex-wrap items-center gap-3 text-sm">
          <p role="alert" className="font-medium text-danger">
            {intl.formatMessage({ id: "planning.edits.oldNumbers" })}{" "}
            {intl.formatMessage({ id: errorMessage(grid.refreshCode) })}
          </p>
          <Button size="sm" variant="secondary" onClick={grid.refresh}>
            {intl.formatMessage({ id: "common.retry" })}
          </Button>
        </div>
      )}
    </>
  );
}
