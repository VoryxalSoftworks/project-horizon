import { Link, useNavigate } from "@tanstack/react-router";
import { useState } from "react";
import { useIntl } from "react-intl";
import { Button, cx, focusRing, TextField } from "@horizon/web-kit/design-system";
import { Failure, MoreButton, useFormat, usePages } from "@horizon/web-kit/lib";

import { useConsole } from "../../auth/SignIn";
import { listTenants } from "./api";
import { readError, TenantStatus } from "./words";

/** What the service takes for the start of a slug. */
const SLUG = /^[a-z][a-z0-9-]{0,39}$/;

/** Every tenant by its short name, or those whose short name starts with `slug`. */
export function TenantsPage({ slug }: { slug: string }) {
  const intl = useIntl();
  const { date } = useFormat();
  const { api } = useConsole();
  const navigate = useNavigate();
  const [round, setRound] = useState(0);
  const [typed, setTyped] = useState(slug);
  const [typedFor, setTypedFor] = useState(slug);
  const [isInvalid, setInvalid] = useState(false);
  const pages = usePages((cursor) => listTenants(api, slug, cursor), `${slug} ${String(round)}`);

  if (typedFor !== slug) {
    // Another address, by Back or a link: the field follows it.
    setTypedFor(slug);
    setTyped(slug);
  }

  const search = () => {
    const wanted = typed.trim().toLowerCase();
    if (wanted !== "" && !SLUG.test(wanted)) {
      setInvalid(true);
      return;
    }
    void navigate({ to: "/tenants", search: wanted === "" ? {} : { slug: wanted } });
  };

  return (
    <div className="flex max-w-5xl flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-semibold">{intl.formatMessage({ id: "tenants.title" })}</h1>
        <div className="flex flex-wrap gap-3">
          <Button asChild variant="secondary">
            <Link to="/tenant-requests">{intl.formatMessage({ id: "tenantRequests.title" })}</Link>
          </Button>
          <Button asChild>
            <Link to="/tenant-requests/new">
              {intl.formatMessage({ id: "tenantRequests.new" })}
            </Link>
          </Button>
        </div>
      </div>
      <form
        role="search"
        noValidate
        className="flex flex-wrap items-start gap-3"
        onSubmit={(event) => {
          event.preventDefault();
          search();
        }}
      >
        <TextField
          label={intl.formatMessage({ id: "tenants.searchLabel" })}
          hint={intl.formatMessage({ id: "tenants.searchHint" })}
          error={isInvalid ? intl.formatMessage({ id: "tenants.searchInvalid" }) : undefined}
          value={typed}
          autoCapitalize="none"
          autoComplete="off"
          spellCheck={false}
          onChange={(event) => {
            setTyped(event.target.value);
            setInvalid(false);
          }}
        />
        <Button type="submit" className="mt-6">
          {intl.formatMessage({ id: "tenants.search" })}
        </Button>
        {slug !== "" && (
          <Button asChild variant="secondary" className="mt-6">
            <Link to="/tenants" search={{}}>
              {intl.formatMessage({ id: "tenants.all" })}
            </Link>
          </Button>
        )}
      </form>
      {pages.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {pages.state === "failed" && (
        <Failure
          code={pages.code ?? "unexpected"}
          message={readError}
          onRetry={() => {
            setRound((before) => before + 1);
          }}
        />
      )}
      {pages.state === "ready" && pages.items.length === 0 && (
        <p role="status">
          {slug === ""
            ? intl.formatMessage({ id: "tenants.empty" })
            : intl.formatMessage({ id: "tenants.noneFound" }, { slug })}
        </p>
      )}
      {pages.items.length > 0 && (
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <caption className="sr-only">{intl.formatMessage({ id: "tenants.title" })}</caption>
            <thead className="text-left text-fg-muted">
              <tr>
                {(
                  ["tenants.slug", "tenants.name", "tenants.status", "tenants.created"] as const
                ).map((id) => (
                  <th key={id} scope="col" className="py-2 pr-3">
                    {intl.formatMessage({ id })}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {pages.items.map((tenant) => (
                <tr key={tenant.id} className="border-t border-line-subtle">
                  <th scope="row" className="py-2 pr-3 text-left font-medium wrap-anywhere">
                    <Link
                      to="/tenants/$tenantId"
                      params={{ tenantId: tenant.id }}
                      className={cx("rounded-control text-accent underline", focusRing)}
                    >
                      {tenant.slug}
                    </Link>
                  </th>
                  <td className="py-2 pr-3 wrap-anywhere">{tenant.name}</td>
                  <td className="py-2 pr-3">
                    <TenantStatus status={tenant.status} />
                  </td>
                  <td className="py-2 whitespace-nowrap">{date(new Date(tenant.created_at))}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <MoreButton pages={pages} message={readError} />
    </div>
  );
}
