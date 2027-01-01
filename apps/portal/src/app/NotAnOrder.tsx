import { useIntl } from "react-intl";
import { cx } from "@horizon/web-kit/design-system";

/** On every page of the portal, the sign-in's too: nobody is to produce or ship on these numbers alone. */
export function NotAnOrder({ className }: { className?: string }) {
  const intl = useIntl();
  return (
    <p className={cx("text-sm font-medium text-fg", className)}>
      {intl.formatMessage({ id: "notAnOrder" })}
    </p>
  );
}
