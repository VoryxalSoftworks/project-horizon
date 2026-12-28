import { useState } from "react";
import { useIntl } from "react-intl";

import { Badge, Button, Card } from "../../../design-system";
import { ActionForm } from "../../../lib/ActionForm";
import { useFormat } from "../../../lib/format";
import { roleName } from "../messages";
import { putConnection, type Connection, type Read } from "./api";
import { ConnectionForm } from "./ConnectionForm";
import { connectionIn, draftOf } from "./settings";
import type { Ask } from "./SsoPage";
import { connectionLabel, errorMessage, providerName } from "./words";

export interface ConnectionCardProps {
  read: Read;
  busy: boolean;
  onAsk: Ask;
}

/** The connection to the organization's provider: what it is, the form that changes it, and its switch. */
export function ConnectionCard({ read, busy, onAsk }: ConnectionCardProps) {
  const intl = useIntl();
  const { connection, domains } = read.sso;
  const [open, setOpen] = useState<"edit" | "off">();
  const [refused, setRefused] = useState<string>();
  const close = () => {
    setOpen(undefined);
  };
  /** Sends the connection as it is, on or off. The client secret stays where it is. */
  const turn = (now: Connection, enabled: boolean) =>
    onAsk(
      () => putConnection(read.version, connectionIn(draftOf(now), enabled)),
      (sso) => sso.connection?.error_code,
    );

  return (
    <Card
      title={intl.formatMessage({ id: "admin.sso.connection" })}
      actions={
        <div className="flex flex-wrap gap-2">
          <Button
            size="sm"
            variant="secondary"
            disabled={busy}
            aria-expanded={open === "edit"}
            onClick={() => {
              setRefused(undefined);
              setOpen("edit");
            }}
          >
            {intl.formatMessage({
              id: connection === null ? "admin.sso.connect" : "admin.sso.edit",
            })}
          </Button>
          {connection !== null && (
            <Button
              size="sm"
              variant="secondary"
              disabled={busy}
              onClick={() => {
                setRefused(undefined);
                if (connection.enabled) setOpen("off");
                else void turn(connection, true).then(setRefused);
              }}
            >
              {intl.formatMessage({
                id: connection.enabled ? "admin.sso.switchOff" : "admin.sso.switchOn",
              })}
            </Button>
          )}
        </div>
      }
    >
      {refused !== undefined && (
        <p role="alert" className="mb-3 font-medium text-danger">
          {intl.formatMessage({ id: errorMessage(refused) })}
        </p>
      )}
      {open === "off" && connection !== null && (
        <SwitchOff
          onAsk={async () => {
            const why = await turn(connection, false);
            if (why === undefined) close();
            return why;
          }}
          onClose={close}
        />
      )}
      {open === "edit" ? (
        <ConnectionForm
          key={read.version}
          now={connection}
          provenDomain={domains.some(({ state }) => state === "proven")}
          onSend={async (wanted) => {
            const why = await onAsk(
              () => putConnection(read.version, wanted),
              (sso) => sso.connection?.error_code,
            );
            if (why === undefined) close();
            if (why !== "precondition_failed") return why;
            setRefused(why); // the form starts again from what there is now
            return undefined;
          }}
          onClose={close}
        />
      ) : connection === null ? (
        <p>{intl.formatMessage({ id: "admin.sso.connection.none" })}</p>
      ) : (
        <Summary connection={connection} />
      )}
    </Card>
  );
}

function Summary({ connection }: { connection: Connection }) {
  const intl = useIntl();
  const { date, day } = useFormat();
  const label = connectionLabel(connection);
  const ends = [
    ...connection.certificates.map(({ ends_at: at, ends_soon: soon }) => ({
      id: "admin.sso.certificateEnds" as const,
      day: date(new Date(at)),
      soon,
    })),
    ...(connection.client_secret_ends_on === null
      ? []
      : [
          {
            id: "admin.sso.secretEnds" as const,
            day: day(connection.client_secret_ends_on),
            soon: connection.client_secret_ends_soon,
          },
        ]),
  ];
  return (
    <div className="flex flex-col gap-2">
      <p className="flex flex-wrap items-center gap-3">
        <span className="font-medium">{providerName(intl, connection.provider)}</span>
        <Badge tone={label.tone}>{intl.formatMessage({ id: label.id })}</Badge>
      </p>
      {connection.error_code !== null && (
        <p className="font-medium text-danger">
          {intl.formatMessage({ id: errorMessage(connection.error_code) })}
        </p>
      )}
      {ends.map((each, index) => (
        <p key={index} className="flex flex-wrap items-center gap-3">
          {intl.formatMessage({ id: each.id }, { day: each.day })}
          {each.soon && (
            <Badge tone="warning">{intl.formatMessage({ id: "admin.sso.endsSoon" })}</Badge>
          )}
        </p>
      ))}
      {connection.groups.length === 0 ? (
        <p>{intl.formatMessage({ id: "admin.sso.groups.none" })}</p>
      ) : (
        <>
          <p>{intl.formatMessage({ id: "admin.sso.groups.decide" })}</p>
          <ul className="list-disc pl-5">
            {connection.groups.map(({ group, role }) => (
              <li key={`${role} ${group}`} className="wrap-anywhere">
                {group}: {roleName(intl, role)}
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}

interface SwitchOffProps {
  onAsk: () => Promise<string | undefined>;
  onClose: () => void;
}

function SwitchOff({ onAsk, onClose }: SwitchOffProps) {
  const intl = useIntl();
  const [code, setCode] = useState<string>();
  const action = intl.formatMessage({ id: "admin.sso.switchOff" });
  return (
    <div className="mb-4">
      <ActionForm
        danger
        label={action}
        action={intl.formatMessage({ id: "admin.sso.switchOff.confirm" })}
        message={errorMessage}
        code={code}
        onSubmit={async () => {
          setCode(undefined);
          setCode(await onAsk());
        }}
        onClose={onClose}
      >
        <p>{intl.formatMessage({ id: "admin.sso.switchOff.about" })}</p>
      </ActionForm>
    </div>
  );
}
