import { useState } from "react";
import { useIntl } from "react-intl";

import { Badge, Button, Card, TextField } from "../../../design-system";
import { ActionForm } from "../../../lib/ActionForm";
import { ApiError } from "../../../lib/apiError";
import { addDomain, removeDomain, verifyDomain, type Domain } from "./api";
import type { Ask } from "./SsoPage";
import { domainLabel, errorMessage } from "./words";

export interface DomainsCardProps {
  domains: readonly Domain[];
  busy: boolean;
  onAsk: Ask;
  /** A domain was added: read the list again. */
  onAdded: () => void;
}

type Open = { form: "add" } | { form: "remove"; id: string };

/** The domains of the organization's e-mail addresses, each proven by a DNS record. */
export function DomainsCard({ domains, busy, onAsk, onAdded }: DomainsCardProps) {
  const intl = useIntl();
  const [open, setOpen] = useState<Open>();
  const [refused, setRefused] = useState<{ id: string; code: string }>();
  const close = () => {
    setOpen(undefined);
  };
  const failureOf = (id: string) => (sso: { domains: readonly Domain[] }) =>
    sso.domains.find((each) => each.id === id)?.error_code;

  return (
    <Card
      title={intl.formatMessage({ id: "admin.sso.domains" })}
      actions={
        <Button
          size="sm"
          variant="secondary"
          disabled={busy}
          aria-expanded={open?.form === "add"}
          onClick={() => {
            setOpen({ form: "add" });
          }}
        >
          {intl.formatMessage({ id: "admin.sso.domain.add" })}
        </Button>
      }
    >
      <p className="mb-3">{intl.formatMessage({ id: "admin.sso.domains.about" })}</p>
      {open?.form === "add" && (
        <AddForm
          domains={domains}
          onAdded={() => {
            close();
            onAdded();
          }}
          onClose={close}
        />
      )}
      {domains.length === 0 && <p>{intl.formatMessage({ id: "admin.sso.domains.none" })}</p>}
      <ul className="flex flex-col">
        {domains.map((domain) => {
          const { id, tone } = domainLabel(domain);
          const code = refused?.id === domain.id ? refused.code : domain.error_code;
          const named = (action: "verify" | "remove") =>
            intl.formatMessage(
              { id: "admin.members.actionOn" },
              {
                action: intl.formatMessage({ id: `admin.sso.domain.${action}` }),
                member: domain.name,
              },
            );
          return (
            <li key={domain.id} className="flex flex-col gap-2 border-t border-line-subtle py-3">
              <div className="flex flex-wrap items-center gap-3">
                <span className="font-medium wrap-anywhere">{domain.name}</span>
                <Badge tone={tone}>{intl.formatMessage({ id })}</Badge>
                {domain.state === "pending" && (
                  <Button
                    size="sm"
                    disabled={busy}
                    aria-label={named("verify")}
                    onClick={() => {
                      setRefused(undefined);
                      void onAsk(() => verifyDomain(domain.id), failureOf(domain.id)).then(
                        (why) => {
                          if (why !== undefined) setRefused({ id: domain.id, code: why });
                        },
                      );
                    }}
                  >
                    {intl.formatMessage({ id: "admin.sso.domain.verify" })}
                  </Button>
                )}
                {domain.state !== "checking" && (
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={busy}
                    aria-label={named("remove")}
                    onClick={() => {
                      setOpen({ form: "remove", id: domain.id });
                    }}
                  >
                    {intl.formatMessage({ id: "admin.sso.domain.remove" })}
                  </Button>
                )}
              </div>
              {code !== null && (
                <p className="font-medium text-danger">
                  {intl.formatMessage({ id: errorMessage(code) })}
                </p>
              )}
              {(domain.state === "pending" || domain.state === "checking") && (
                <dl className="grid gap-x-4 gap-y-1 sm:grid-cols-[auto_1fr]">
                  <dt className="font-medium">
                    {intl.formatMessage({ id: "admin.sso.domain.recordName" })}
                  </dt>
                  <dd className="wrap-anywhere">
                    <code>{domain.record_name}</code>
                  </dd>
                  <dt className="font-medium">
                    {intl.formatMessage({ id: "admin.sso.domain.recordValue" })}
                  </dt>
                  <dd className="wrap-anywhere">
                    <code>{domain.record_value}</code>
                  </dd>
                </dl>
              )}
              {open?.form === "remove" && open.id === domain.id && (
                <RemoveForm
                  domain={domain}
                  label={named("remove")}
                  onAsk={async () => {
                    const why = await onAsk(() => removeDomain(domain.id), failureOf(domain.id));
                    if (why === undefined) close();
                    return why;
                  }}
                  onClose={close}
                />
              )}
            </li>
          );
        })}
      </ul>
    </Card>
  );
}

interface AddFormProps {
  domains: readonly Domain[];
  onAdded: () => void;
  onClose: () => void;
}

function AddForm({ domains, onAdded, onClose }: AddFormProps) {
  const intl = useIntl();
  const [name, setName] = useState("");
  const [flaw, setFlaw] = useState<"invalid" | "there">();
  const [code, setCode] = useState<string>();

  async function submit() {
    const wanted = name.trim().toLowerCase().replace(/\.$/, "");
    const found = domains.some((each) => each.name === wanted)
      ? "there"
      : /^([a-z0-9-]+\.)+[a-z][a-z0-9-]*$/.test(wanted)
        ? undefined
        : "invalid";
    setFlaw(found);
    setCode(undefined);
    if (found !== undefined) return;
    try {
      await addDomain(wanted);
    } catch (error) {
      setCode(error instanceof ApiError ? error.code : "unexpected");
      return;
    }
    onAdded();
  }

  return (
    <div className="mb-4">
      <ActionForm
        label={intl.formatMessage({ id: "admin.sso.domain.add" })}
        action={intl.formatMessage({ id: "admin.sso.domain.add" })}
        message={errorMessage}
        code={code}
        onSubmit={submit}
        onClose={onClose}
      >
        <TextField
          label={intl.formatMessage({ id: "admin.sso.domain.name" })}
          hint={intl.formatMessage({ id: "admin.sso.domain.hint" })}
          autoComplete="off"
          maxLength={220}
          value={name}
          error={
            flaw === undefined ? undefined : intl.formatMessage({ id: `admin.sso.domain.${flaw}` })
          }
          onChange={(event) => {
            setName(event.target.value);
          }}
        />
      </ActionForm>
    </div>
  );
}

interface RemoveFormProps {
  domain: Domain;
  label: string;
  onAsk: () => Promise<string | undefined>;
  onClose: () => void;
}

function RemoveForm({ domain, label, onAsk, onClose }: RemoveFormProps) {
  const intl = useIntl();
  const [code, setCode] = useState<string>();
  return (
    <ActionForm
      danger
      label={label}
      action={intl.formatMessage({ id: "admin.sso.domain.remove" })}
      message={errorMessage}
      code={code}
      onSubmit={async () => {
        setCode(undefined);
        setCode(await onAsk());
      }}
      onClose={onClose}
    >
      <p>{intl.formatMessage({ id: "admin.sso.domain.confirm" }, { domain: domain.name })}</p>
    </ActionForm>
  );
}
