import { useId, useState } from "react";
import { useIntl } from "react-intl";

import { Button, cx, focusRing, TextField } from "../../../design-system";
import { ActionForm } from "../../../lib/ActionForm";
import { useFormat } from "../../../lib/format";
import { SelectField } from "../../../lib/SelectField";
import { isRole, roleName, ROLES } from "../messages";
import type { Connection, ConnectionIn, Pair } from "./api";
import {
  connectionIn,
  draftOf,
  flawsOf,
  isProvider,
  MAX_PAIRS,
  needsSecret,
  pairsChange,
  pairsOf,
  PROVIDERS,
  type Draft,
  type Field,
  type Flaw,
} from "./settings";
import { errorMessage, providerName } from "./words";

export interface ConnectionFormProps {
  /** The connection there is. */
  now: Connection | null;
  /** Whether a new connection can be on. */
  provenDomain: boolean;
  /** Answers why the API refused it, or undefined. */
  onSend: (connection: ConnectionIn) => Promise<string | undefined>;
  onClose: () => void;
}

/** The provider's settings and the pairs of group and role. The client secret is only ever typed here: the API never
 * gives it back, and it goes with the form. */
export function ConnectionForm({ now, provenDomain, onSend, onClose }: ConnectionFormProps) {
  const intl = useIntl();
  const { date } = useFormat();
  const id = useId();
  const [draft, setDraft] = useState<Draft>(() => draftOf(now));
  const [enabled, setEnabled] = useState(now?.enabled ?? provenDomain);
  const [flaws, setFlaws] = useState<Partial<Record<Field, Flaw>>>({});
  const [asking, setAsking] = useState(false); // whether to sign people out
  const [code, setCode] = useState<string>();

  const change = (part: Partial<Draft>) => {
    setAsking(false);
    setDraft((before) => {
      const after = { ...before, ...part };
      // The day belongs to the secret there is: another secret or provider has its own.
      const other =
        after.provider !== before.provider ||
        (before.clientSecret === "" && after.clientSecret !== "");
      return other && after.secretEndsOn === now?.client_secret_ends_on
        ? { ...after, secretEndsOn: "" }
        : after;
    });
  };
  const flaw = (field: Field) => {
    const found = flaws[field];
    return found === undefined ? undefined : intl.formatMessage({ id: `admin.sso.flaw.${found}` });
  };
  const field = (
    name: Exclude<Field, "provider" | "pairs" | "added">,
    hint?: string,
    type: "text" | "date" | "password" = "text",
  ) => (
    <TextField
      label={intl.formatMessage({ id: `admin.sso.field.${name}` })}
      hint={hint}
      type={type}
      autoComplete={type === "password" ? "new-password" : "off"}
      value={draft[name]}
      error={flaw(name)}
      onChange={(event) => {
        change({ [name]: event.target.value });
      }}
    />
  );

  async function submit() {
    const found = flawsOf(draft, now);
    setFlaws(found);
    setCode(undefined);
    if (Object.keys(found).length > 0) return;
    if (pairsChange(draft, now) && !asking) {
      setAsking(true);
      return;
    }
    const refused = await onSend(connectionIn(draft, enabled));
    setAsking(false);
    setCode(refused);
  }

  const saml = draft.provider === "saml";
  return (
    <ActionForm
      label={intl.formatMessage({ id: "admin.sso.connection" })}
      action={intl.formatMessage({ id: asking ? "admin.sso.saveAndSignOut" : "admin.sso.save" })}
      danger={asking}
      message={errorMessage}
      code={code}
      onSubmit={submit}
      onClose={onClose}
    >
      <SelectField
        label={intl.formatMessage({ id: "admin.sso.field.provider" })}
        value={draft.provider}
        onChange={(chosen) => {
          if (isProvider(chosen)) change({ provider: chosen });
        }}
      >
        {PROVIDERS.map((each) => (
          <option key={each} value={each}>
            {providerName(intl, each)}
          </option>
        ))}
      </SelectField>
      <p>{intl.formatMessage({ id: `admin.sso.provider.${draft.provider}.about` })}</p>

      {saml ? (
        <>
          {field("entityId")}
          {field("signInUrl", intl.formatMessage({ id: "admin.sso.hint.signInUrl" }))}
          {now !== null && now.certificates.length > 0 && (
            <fieldset className="flex flex-col gap-2">
              <legend className="mb-2 font-medium">
                {intl.formatMessage({ id: "admin.sso.certificates" })}
              </legend>
              {now.certificates.map(({ certificate, ends_at: at }, index) => (
                <div key={certificate} className="flex items-center gap-2">
                  <input
                    id={`${id}-kept-${String(index)}`}
                    type="checkbox"
                    className={cx("accent-accent", focusRing)}
                    checked={draft.kept.includes(certificate)}
                    onChange={(event) => {
                      const { checked } = event.target;
                      change({
                        kept: now.certificates
                          .map((each) => each.certificate)
                          .filter((each) =>
                            each === certificate ? checked : draft.kept.includes(each),
                          ),
                      });
                    }}
                  />
                  <label htmlFor={`${id}-kept-${String(index)}`}>
                    {intl.formatMessage({ id: "admin.sso.keep" }, { day: date(new Date(at)) })}
                  </label>
                </div>
              ))}
            </fieldset>
          )}
          <div className="flex flex-col gap-1">
            <label htmlFor={`${id}-added`} className="font-medium">
              {intl.formatMessage({ id: "admin.sso.field.added" })}
            </label>
            <textarea
              id={`${id}-added`}
              rows={5}
              spellCheck={false}
              value={draft.added}
              aria-invalid={flaws.added !== undefined || undefined}
              aria-describedby={cx(
                `${id}-added-hint`,
                flaws.added !== undefined && `${id}-added-error`,
              )}
              className={cx(
                "rounded-control border bg-surface px-3 py-2 font-mono text-fg",
                flaws.added === undefined ? "border-line" : "border-danger",
                focusRing,
              )}
              onChange={(event) => {
                change({ added: event.target.value });
              }}
            />
            <p id={`${id}-added-hint`} className="text-fg-muted">
              {intl.formatMessage({ id: "admin.sso.hint.added" })}
            </p>
            {flaws.added !== undefined && (
              <p id={`${id}-added-error`} className="font-medium text-danger">
                {flaw("added")}
              </p>
            )}
          </div>
          <fieldset className="grid gap-3 md:grid-cols-2">
            <legend className="mb-2 font-medium">
              {intl.formatMessage({ id: "admin.sso.attributes" })}
            </legend>
            {field("emailAttribute")}
            {field("groupsAttribute")}
            {field("firstNameAttribute")}
            {field("lastNameAttribute")}
          </fieldset>
        </>
      ) : (
        <>
          {draft.provider === "entra" && field("directoryId")}
          {draft.provider === "okta" &&
            field("host", intl.formatMessage({ id: "admin.sso.hint.host" }))}
          {field("clientId")}
          {field(
            "clientSecret",
            intl.formatMessage({
              id: needsSecret(draft, now)
                ? "admin.sso.hint.newSecret"
                : "admin.sso.hint.keptSecret",
            }),
            "password",
          )}
          {draft.provider !== "google" &&
            field(
              "secretEndsOn",
              intl.formatMessage({ id: "admin.sso.hint.secretEndsOn" }),
              "date",
            )}
        </>
      )}

      {draft.provider === "google" ? (
        <p>{intl.formatMessage({ id: "admin.sso.groups.google" })}</p>
      ) : (
        <Pairs
          pairs={draft.pairs}
          error={flaw("pairs")}
          onChange={(pairs) => {
            change({ pairs });
          }}
        />
      )}

      {now === null && (
        <div className="flex items-center gap-2">
          <input
            id={`${id}-enabled`}
            type="checkbox"
            className={cx("accent-accent", focusRing)}
            checked={enabled}
            onChange={(event) => {
              setEnabled(event.target.checked);
            }}
          />
          <label htmlFor={`${id}-enabled`}>
            {intl.formatMessage({ id: "admin.sso.enableNow" })}
          </label>
        </div>
      )}
      {asking && (
        <p role="alert" className="font-medium">
          {intl.formatMessage({
            id:
              pairsOf(draft).length === 0 ? "admin.sso.confirm.noPairs" : "admin.sso.confirm.pairs",
          })}
        </p>
      )}
    </ActionForm>
  );
}

interface PairsProps {
  pairs: readonly Pair[];
  error?: string;
  onChange: (pairs: readonly Pair[]) => void;
}

/** Which group of the provider gives which role. */
function Pairs({ pairs, error, onChange }: PairsProps) {
  const intl = useIntl();
  const replace = (index: number, part: Partial<Pair>) => {
    onChange(pairs.map((each, at) => (at === index ? { ...each, ...part } : each)));
  };
  return (
    <fieldset className="flex flex-col gap-3">
      <legend className="mb-2 font-medium">{intl.formatMessage({ id: "admin.sso.groups" })}</legend>
      <p>{intl.formatMessage({ id: "admin.sso.groups.about" })}</p>
      {pairs.map(({ group, role }, index) => {
        const number = { number: index + 1 };
        return (
          <div key={index} className="flex flex-wrap items-end gap-3">
            <TextField
              label={intl.formatMessage({ id: "admin.sso.groups.group" }, number)}
              autoComplete="off"
              maxLength={256}
              value={group}
              error={group.trim() === "" ? error : undefined}
              onChange={(event) => {
                replace(index, { group: event.target.value });
              }}
            />
            <SelectField
              label={intl.formatMessage({ id: "admin.sso.groups.role" }, number)}
              value={role}
              onChange={(chosen) => {
                if (isRole(chosen)) replace(index, { role: chosen });
              }}
            >
              {ROLES.map((each) => (
                <option key={each} value={each}>
                  {roleName(intl, each)}
                </option>
              ))}
            </SelectField>
            <Button
              variant="secondary"
              onClick={() => {
                onChange(pairs.filter((_, at) => at !== index));
              }}
            >
              {intl.formatMessage({ id: "admin.sso.groups.remove" }, number)}
            </Button>
          </div>
        );
      })}
      <Button
        size="sm"
        variant="secondary"
        className="self-start"
        disabled={pairs.length >= MAX_PAIRS}
        onClick={() => {
          onChange([...pairs, { group: "", role: "viewer" }]);
        }}
      >
        {intl.formatMessage({ id: "admin.sso.groups.add" })}
      </Button>
    </fieldset>
  );
}
