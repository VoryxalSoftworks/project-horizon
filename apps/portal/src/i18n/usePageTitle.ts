import { useEffect } from "react";
import { useIntl } from "react-intl";

import type { MessageId } from "./locales";

/** Names the page in the browser's tab and history. Never with the name of a customer or of a forecast. */
export function usePageTitle(id: MessageId) {
  const intl = useIntl();
  const title = `${intl.formatMessage({ id })} · ${intl.formatMessage({ id: "app.productName" })}`;
  useEffect(() => {
    document.title = title;
  }, [title]);
}
