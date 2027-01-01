import { Link, useNavigate } from "@tanstack/react-router";
import { useState } from "react";
import { useIntl } from "react-intl";
import { Card, cx, focusRing } from "@horizon/web-kit/design-system";
import { Failure, useFormat, useLoad } from "@horizon/web-kit/lib";

import { usePortal } from "../../auth/SignIn";
import { errorText } from "../../i18n/locales";
import { usePageTitle } from "../../i18n/usePageTitle";
import { listCustomers, type Customer } from "./api";
import { Invitation } from "./Invitation";

/** The customers that let the person in, after the invitations that wait for an answer. */
export function CustomersPage() {
  usePageTitle("customers.title");
  const intl = useIntl();
  const { api } = usePortal();
  const navigate = useNavigate();
  const [round, setRound] = useState(0);
  const loaded = useLoad(() => listCustomers(api), String(round));
  return (
    <div className="flex max-w-3xl flex-col gap-4">
      <h1 className="text-2xl font-semibold">{intl.formatMessage({ id: "customers.title" })}</h1>
      {loaded.kind === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {loaded.kind === "failed" && (
        <Failure
          code={loaded.code}
          message={errorText}
          onRetry={() => {
            setRound(round + 1);
          }}
        />
      )}
      {loaded.kind === "ready" && loaded.value.length === 0 && (
        <p>{intl.formatMessage({ id: "customers.none" })}</p>
      )}
      {loaded.kind === "ready" &&
        loaded.value
          .filter((one) => !one.accepted)
          .map((one) => (
            <Card
              key={one.tenant_id}
              title={intl.formatMessage({ id: "invitation.title" }, { customer: one.customer })}
            >
              <Invitation
                customer={one}
                onAccepted={() => {
                  void navigate({
                    to: "/customers/$customerId",
                    params: { customerId: one.tenant_id },
                  });
                }}
              />
            </Card>
          ))}
      {loaded.kind === "ready" && loaded.value.some((one) => one.accepted) && (
        <ul className="flex flex-col gap-3">
          {loaded.value
            .filter((one) => one.accepted)
            .map((one) => (
              <li key={one.tenant_id}>
                <Accepted customer={one} />
              </li>
            ))}
        </ul>
      )}
    </div>
  );
}

function Accepted({ customer }: { customer: Customer }) {
  const intl = useIntl();
  const { date } = useFormat();
  return (
    <div className="flex flex-col gap-1 rounded-card border border-line-subtle bg-surface-raised p-5">
      <Link
        to="/customers/$customerId"
        params={{ customerId: customer.tenant_id }}
        className={cx("self-start rounded-control font-semibold text-accent underline", focusRing)}
      >
        {customer.customer}
      </Link>
      <p className="text-sm text-fg-muted">
        {intl.formatMessage(
          { id: "customers.access" },
          { supplier: customer.supplier, day: date(new Date(customer.ends_at)) },
        )}
      </p>
    </div>
  );
}
