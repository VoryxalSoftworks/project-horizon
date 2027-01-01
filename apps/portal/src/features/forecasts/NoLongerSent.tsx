import { Link } from "@tanstack/react-router";
import { useLayoutEffect, useRef } from "react";
import { useIntl } from "react-intl";
import { cx, focusRing } from "@horizon/web-kit/design-system";

/** In the place of the table, whose numbers hold no more. It takes the focus, whose button is gone. */
export function NoLongerSent({ customerId }: { customerId: string }) {
  const intl = useIntl();
  const words = useRef<HTMLParagraphElement>(null);
  useLayoutEffect(() => {
    words.current?.focus();
  }, []);
  return (
    <div className="flex flex-col items-start gap-3">
      <p ref={words} role="alert" tabIndex={-1} className="focus:outline-none">
        {intl.formatMessage({ id: "lines.gone" })}
      </p>
      <Link
        to="/customers/$customerId"
        params={{ customerId }}
        activeOptions={{ exact: true }}
        className={cx("rounded-control text-accent underline", focusRing)}
      >
        {intl.formatMessage({ id: "lines.goneBack" })}
      </Link>
    </div>
  );
}
