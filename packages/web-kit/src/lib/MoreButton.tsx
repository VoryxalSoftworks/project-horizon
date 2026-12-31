import { useLayoutEffect, useRef } from "react";
import { useIntl } from "react-intl";

import { Button } from "../design-system";
import { useFormat } from "./format";
import type { Pages } from "./usePages";
import type { MessageId } from "./messageId";

export interface MoreButtonProps {
  pages: Pages<unknown>;
  /** The words for a problem code. */
  message: (code: string) => MessageId;
}

/** Under a list that grows a page at a time: its next page, how much is shown, and why a page did not come. The
 * button stays while a page loads, so a keyboard keeps its place; after the last page the count takes the focus. */
export function MoreButton({ pages, message }: MoreButtonProps) {
  const intl = useIntl();
  const { number } = useFormat();
  const count = useRef<HTMLParagraphElement>(null);
  const asked = useRef(false);
  const { more, loadingMore, items, code } = pages;
  const shown = more !== undefined || loadingMore;
  useLayoutEffect(() => {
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
          {intl.formatMessage({ id: loadingMore ? "common.loading" : "common.more" })}
        </Button>
      )}
      <p ref={count} role="status" tabIndex={-1} className="text-sm text-fg-muted">
        {intl.formatMessage({ id: "common.shown" }, { count: number(items.length) })}
      </p>
      {code !== undefined && <p role="alert">{intl.formatMessage({ id: message(code) })}</p>}
    </div>
  );
}
