import { useEffect, useId, type ReactNode } from "react";
import { useIntl } from "react-intl";
import contract from "virtual:api-contract";
import { cx, focusRing } from "@horizon/web-kit/design-system";

import type { MessageId } from "../../i18n/locales";
import type { Operation } from "./contract";

/** A permission a key can be given, in words. One the app has no words for yet shows by its name alone. */
const permissionNames: Record<string, MessageId | undefined> = {
  "data.read": "developers.permission.data.read",
  "data.ingest": "developers.permission.data.ingest",
  "forecast_runs.start": "developers.permission.forecast_runs.start",
  "scim.provision": "developers.permission.scim.provision",
};

const errors: readonly { status: string; code?: string; meaning: MessageId }[] = [
  { status: "400", meaning: "developers.errors.400" },
  { status: "401", code: "unauthenticated", meaning: "developers.errors.401" },
  { status: "403", code: "forbidden", meaning: "developers.errors.403" },
  { status: "404", meaning: "developers.errors.404" },
  { status: "409", meaning: "developers.errors.409" },
  { status: "410", code: "export_expired", meaning: "developers.errors.410" },
  { status: "412", code: "precondition_failed", meaning: "developers.errors.412" },
  { status: "413", code: "request_too_large", meaning: "developers.errors.413" },
  { status: "422", meaning: "developers.errors.422" },
  { status: "428", code: "precondition_required", meaning: "developers.errors.428" },
  { status: "429", code: "rate_limited", meaning: "developers.errors.429" },
  { status: "500", meaning: "developers.errors.500" },
  { status: "503", meaning: "developers.errors.503" },
];

/** The API is on the app's own origin, under /api (api/client.ts). */
function makeKey(api: string): string {
  return `curl -X POST ${api}/v1/api-keys \\
  -H "Authorization: Bearer $ACCESS_TOKEN" \\
  -H "Content-Type: application/json" \\
  -d '{"name": "erp", "permissions": ["data.read"], "expires_in_days": 90}'`;
}

function useKey(api: string): string {
  return `curl ${api}/v1/me \\
  -H "Authorization: Bearer $HORIZON_API_KEY"

curl "${api}/v1/forecast-runs?limit=10" \\
  -H "Authorization: Bearer $HORIZON_API_KEY"`;
}

/** The developer portal: how to call the API with a key, and what a key can call, from the contract itself. */
export default function DevelopersPage() {
  const intl = useIntl();
  const text = (id: MessageId) => intl.formatMessage({ id });
  const title = text("developers.title");
  useEffect(() => {
    document.title = title;
  }, [title]);
  const api = `${window.location.origin}/api`;
  return (
    <div className="flex flex-col gap-8">
      <div className="flex flex-col gap-3">
        <h1 className="text-2xl font-semibold">{title}</h1>
        <p>{text("developers.intro")}</p>
        <p>
          <a
            href="/openapi.yaml"
            download
            className={cx("rounded-control font-medium underline", focusRing)}
          >
            {intl.formatMessage({ id: "developers.contract" }, { version: contract.version })}
          </a>
        </p>
        <p className="text-sm text-fg-muted">{text("developers.contract.about")}</p>
      </div>

      <Section title={text("developers.key.title")}>
        <p>{text("developers.key.make")}</p>
        <Code label={text("developers.key.example")}>{makeKey(api)}</Code>
        <p>{text("developers.key.once")}</p>
        <p>{text("developers.key.expiry")}</p>
        <p>{text("developers.key.revoke")}</p>
      </Section>

      <Section title={text("developers.call.title")}>
        <p>{text("developers.call.about")}</p>
        <Code label={text("developers.call.example")}>{useKey(api)}</Code>
      </Section>

      <Section title={text("developers.operations.title")}>
        <p>{text("developers.operations.about")}</p>
        {contract.permissions.map((permission) => (
          <Operations
            key={permission}
            permission={permission}
            operations={contract.operations.filter((one) => one.permission === permission)}
          />
        ))}
      </Section>

      <Section title={text("developers.pages.title")}>
        <p>{text("developers.pages.about")}</p>
      </Section>
      <Section title={text("developers.retry.title")}>
        <p>{text("developers.retry.about")}</p>
      </Section>
      <Section title={text("developers.changes.title")}>
        <p>{text("developers.changes.about")}</p>
      </Section>
      <Section title={text("developers.limits.title")}>
        <p>{text("developers.limits.about")}</p>
      </Section>

      <Section title={text("developers.errors.title")}>
        <p>{text("developers.errors.about")}</p>
        <Table
          label={text("developers.errors.title")}
          columns={[text("developers.errors.status"), text("developers.errors.meaning")]}
          rows={errors.map(({ status, code, meaning }) => ({
            key: status,
            head: <code>{code === undefined ? status : `${status} ${code}`}</code>,
            cell: text(meaning),
          }))}
        />
      </Section>

      <Section title={text("developers.versions.title")}>
        <p>{text("developers.versions.about")}</p>
      </Section>
    </div>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  const id = useId();
  return (
    <section aria-labelledby={id} className="flex flex-col gap-3">
      <h2 id={id} className="text-xl font-semibold">
        {title}
      </h2>
      {children}
    </section>
  );
}

/** Scrolls sideways on a narrow screen, so it takes the focus: the keyboard can scroll it too. */
function Code({ label, children }: { label: string; children: string }) {
  return (
    <pre
      role="region"
      aria-label={label}
      // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex
      tabIndex={0}
      className={cx(
        "overflow-x-auto rounded-control border border-line-subtle bg-surface-raised p-4 text-sm",
        focusRing,
      )}
    >
      <code>{children}</code>
    </pre>
  );
}

function Operations({
  permission,
  operations,
}: {
  permission: string;
  operations: readonly Operation[];
}) {
  const intl = useIntl();
  const name = permissionNames[permission];
  const id = useId();
  return (
    <div className="flex flex-col gap-2">
      <h3 id={id} className="font-semibold">
        {name !== undefined && `${intl.formatMessage({ id: name })} `}
        <code className="text-sm font-normal text-fg-muted">{permission}</code>
      </h3>
      <Table
        labelledBy={id}
        columns={[
          intl.formatMessage({ id: "developers.operations.operation" }),
          intl.formatMessage({ id: "developers.operations.summary" }),
        ]}
        rows={operations.map(({ method, path, summary }) => ({
          key: `${method} ${path}`,
          head: <code>{`${method} ${path}`}</code>,
          cell: <span lang="en">{summary}</span>,
        }))}
      />
    </div>
  );
}

function Table({
  label,
  labelledBy,
  columns,
  rows,
}: {
  label?: string;
  labelledBy?: string;
  columns: readonly [string, string];
  rows: readonly { key: string; head: ReactNode; cell: ReactNode }[];
}) {
  return (
    <table aria-label={label} aria-labelledby={labelledBy} className="w-full text-left text-sm">
      <thead>
        <tr className="border-b border-line">
          {columns.map((column) => (
            <th key={column} scope="col" className="py-2 pr-4 font-medium">
              {column}
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {rows.map(({ key, head, cell }) => (
          <tr key={key} className="border-b border-line-subtle align-top">
            <th scope="row" className="py-2 pr-4 font-normal break-all">
              {head}
            </th>
            <td className="py-2">{cell}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
