import { useEffect, useRef } from "react";
import { useIntl } from "react-intl";

import { Button } from "../../design-system";
import { useFormat } from "../../lib/format";
import type { Pages } from "../../lib/usePages";
import { errorMessage } from "./messages";

/** Under a list that grows a page at a time: its next page, how much is shown, and why a page did not come. The
 * button stays while a page loads, so a keyboard keeps its place; after the last page the count takes the focus. */
export function MoreButton({ pages }: { pages: Pages<unknown> }) {
  const intl = useIntl();
  const { number } = useFormat();
  const count = useRef<HTMLParagraphElement>(null);
  const asked = useRef(false);
  const { more, loadingMore, items, code } = pages;
  const shown = more !== undefined || loadingMore;
  useEffect(() => {
    if (!shown && asked.current) count.current?.focus();
    if (!shown) asked.current = false;
  }, [shown]);
  if (pages.state !== "ready" || items.length === 0) return null;
  return (
    <div className="mt-3 flex flex-wrap items-center gap-3">
      {shown && (
        <Button
          size="sm"
          variant="secondary"
          aria-disabled={loadingMore}
          onClick={() => {
            asked.current = true;
            more?.();
          }}
        >
          {intl.formatMessage({ id: loadingMore ? "data.loading" : "data.more" })}
        </Button>
      )}
      <p ref={count} role="status" tabIndex={-1} className="text-sm text-fg-muted">
        {intl.formatMessage({ id: "data.shown" }, { count: number(items.length) })}
      </p>
      {code !== undefined && <p role="alert">{intl.formatMessage({ id: errorMessage(code) })}</p>}
    </div>
  );
}
