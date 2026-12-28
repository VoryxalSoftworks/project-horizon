import { useState } from "react";
import { useIntl } from "react-intl";

import { useAccount } from "../../auth/AuthProvider";
import type { Edit } from "./edits";

/** How many edits of others came into the numbers since the page was opened. Said once for each time that the numbers were
 * read, however many edits were in it. In the page from the start, so that a screen reader says it. */
export function LiveStatus({ edits, seq }: { edits: Edit[]; seq?: number }) {
  const intl = useIntl();
  const { me } = useAccount();
  /** What the first numbers had. */
  const [start, setStart] = useState<number>();
  if (start === undefined && seq !== undefined) setStart(seq);
  const count = edits.filter(
    (edit) =>
      start !== undefined &&
      seq !== undefined &&
      edit.seq > start &&
      edit.seq <= seq &&
      edit.status === "applied" &&
      edit.created_by !== me.user_id,
  ).length;
  return (
    <p role="status" className="text-sm text-fg-muted empty:sr-only">
      {count > 0 && intl.formatMessage({ id: "planning.live.changed" }, { count })}
    </p>
  );
}
