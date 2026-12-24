/** The three things asked of the members screen. Each stays open, with the reason, when the API refuses what it asks;
 * `onAsk` answers that reason, or undefined once the change is accepted. */
import { useEffect, useRef, useState, type ReactNode } from "react";
import { useIntl } from "react-intl";

import { Button, TextField } from "../../design-system";
import { ApiError } from "../../lib/apiError";
import { Failure } from "../../lib/Failure";
import { SelectField } from "../../lib/SelectField";
import { useLoad } from "../../lib/useLoad";
import {
  changeRoles,
  getMember,
  invite,
  removeMember,
  type MailLocale,
  type Member,
  type MemberChange,
  type Role,
} from "./api";
import { errorMessage, isRole } from "./messages";
import { RoleChoice } from "./RoleChoice";

export type Ask = (
  request: () => Promise<MemberChange>,
  /** The address an invitation goes to. */
  invited?: string,
) => Promise<string | undefined>;

interface FormProps {
  /** Names the form. */
  label: string;
  action: string;
  danger?: boolean;
  code?: string;
  children: ReactNode;
  /** Sends the form, unless something is missing. */
  onSubmit: () => Promise<void>;
  onClose: () => void;
}

/** Takes the focus as it opens, which also brings it into view. */
function Form({ label, action, danger = false, code, children, onSubmit, onClose }: FormProps) {
  const intl = useIntl();
  const [sending, setSending] = useState(false);
  const form = useRef<HTMLFormElement>(null);
  useEffect(() => {
    form.current?.focus();
  }, []);
  return (
    <form
      ref={form}
      tabIndex={-1}
      aria-label={label}
      noValidate
      className="flex flex-col gap-4 focus:outline-none"
      onSubmit={(event) => {
        event.preventDefault();
        if (sending) return;
        setSending(true);
        void onSubmit().finally(() => {
          setSending(false);
        });
      }}
    >
      {children}
      {code !== undefined && (
        <p role="alert" className="text-sm font-medium text-danger">
          {intl.formatMessage({ id: errorMessage(code) })}
        </p>
      )}
      <div className="flex flex-wrap gap-3">
        <Button type="submit" variant={danger ? "danger" : "primary"} aria-disabled={sending}>
          {action}
        </Button>
        <Button variant="secondary" disabled={sending} onClick={onClose}>
          {intl.formatMessage({ id: "admin.members.close" })}
        </Button>
      </div>
    </form>
  );
}

export interface InviteFormProps {
  /** Someone invited before, to invite again. */
  member?: Member;
  onAsk: Ask;
  onClose: () => void;
}

export function InviteForm({ member, onAsk, onClose }: InviteFormProps) {
  const intl = useIntl();
  const [email, setEmail] = useState(member?.email ?? "");
  const [roles, setRoles] = useState<Role[]>(member?.roles.filter(isRole) ?? []);
  const [locale, setLocale] = useState<MailLocale>(intl.locale.startsWith("en") ? "en" : "pt-BR");
  const [missing, setMissing] = useState({ email: false, roles: false });
  const [code, setCode] = useState<string>();
  // One key for one invitation: sent again after an answer that was lost, it sends no second mail.
  const sent = useRef({ content: "", key: "" });

  async function submit() {
    const address = email.trim();
    const lacks = { email: !/^\S+@\S+\.\S+$/.test(address), roles: roles.length === 0 };
    setMissing(lacks);
    setCode(undefined);
    if (lacks.email || lacks.roles) return;
    const invitation = { email: address, roles, locale };
    const content = JSON.stringify(invitation);
    if (sent.current.content !== content) sent.current = { content, key: crypto.randomUUID() };
    setCode(await onAsk(() => invite(invitation, sent.current.key), address));
  }

  return (
    <Form
      label={intl.formatMessage({ id: "admin.members.invite" })}
      action={intl.formatMessage({ id: "admin.members.send" })}
      code={code}
      onSubmit={submit}
      onClose={onClose}
    >
      <TextField
        label={intl.formatMessage({ id: "admin.members.email" })}
        type="email"
        autoComplete="off"
        maxLength={254}
        value={email}
        error={missing.email ? intl.formatMessage({ id: "admin.members.invalidEmail" }) : undefined}
        onChange={(event) => {
          setEmail(event.target.value);
        }}
      />
      <RoleChoice value={roles} onChange={setRoles} missing={missing.roles} />
      <SelectField
        label={intl.formatMessage({ id: "admin.members.mailLocale" })}
        value={locale}
        onChange={(chosen) => {
          setLocale(chosen as MailLocale);
        }}
      >
        <option value="pt-BR">Português (Brasil)</option>
        <option value="en">English</option>
      </SelectField>
    </Form>
  );
}

export interface MemberFormProps {
  member: Member;
  onAsk: Ask;
  onClose: () => void;
}

/** Reads the member again first: the change names the version it was decided from. */
export function RolesForm({ member, onAsk, onClose }: MemberFormProps) {
  const intl = useIntl();
  const [attempt, setAttempt] = useState(0);
  const [changed, setChanged] = useState(false);
  const read = useLoad(() => getMember(member.id), `${member.id}/${String(attempt)}`);
  const again = () => {
    setAttempt((before) => before + 1);
  };
  if (read.kind === "loading")
    return <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>;
  if (read.kind === "failed")
    return <Failure code={read.code} message={errorMessage} onRetry={again} />;
  return (
    <>
      {changed && (
        <p role="alert" className="mb-3">
          {intl.formatMessage({ id: "admin.error.member_changed" })}
        </p>
      )}
      <RolesFields
        key={read.value.version}
        member={read.value.member}
        version={read.value.version}
        onAsk={async (request) => {
          const code = await onAsk(request);
          if (code !== "precondition_failed") return code;
          setChanged(true);
          again();
          return undefined;
        }}
        onClose={onClose}
      />
    </>
  );
}

function RolesFields({ member, version, onAsk, onClose }: MemberFormProps & { version: string }) {
  const intl = useIntl();
  const [roles, setRoles] = useState<Role[]>(member.roles.filter(isRole));
  const [missing, setMissing] = useState(false);
  const [code, setCode] = useState<string>();
  return (
    <Form
      label={intl.formatMessage(
        { id: "admin.members.actionOn" },
        {
          action: intl.formatMessage({ id: "admin.members.changeRoles" }),
          member: member.email ?? member.user_id,
        },
      )}
      action={intl.formatMessage({ id: "admin.members.saveRoles" })}
      code={code}
      onSubmit={async () => {
        setMissing(roles.length === 0);
        setCode(undefined);
        if (roles.length > 0) setCode(await onAsk(() => changeRoles(member.id, version, roles)));
      }}
      onClose={onClose}
    >
      <RoleChoice value={roles} onChange={setRoles} missing={missing} />
      {member.state === "active" && (
        <p className="text-sm text-fg-muted">
          {intl.formatMessage({ id: "admin.members.rolesEffect" })}
        </p>
      )}
    </Form>
  );
}

export function RemoveForm({ member, onAsk, onClose }: MemberFormProps) {
  const intl = useIntl();
  const [code, setCode] = useState<string>();
  const [current, setCurrent] = useState(member);
  const invited = current.state === "invited";
  const action = intl.formatMessage({
    id: invited ? "admin.members.cancelInvitation" : "admin.members.remove",
  });

  /** An invitation accepted since the list was read is a member now: removing them takes another confirmation. */
  async function remove(): Promise<MemberChange> {
    const { member: now } = await getMember(member.id);
    if ((now.state === "invited") !== invited) {
      setCurrent(now);
      throw new ApiError("member_state_changed");
    }
    return removeMember(member.id);
  }

  return (
    <Form
      danger
      label={intl.formatMessage(
        { id: "admin.members.actionOn" },
        { action, member: member.email ?? member.user_id },
      )}
      action={action}
      code={code}
      onSubmit={async () => {
        setCode(undefined);
        setCode(await onAsk(remove));
      }}
      onClose={onClose}
    >
      <p>
        {intl.formatMessage(
          { id: invited ? "admin.members.confirmCancel" : "admin.members.confirmRemove" },
          { member: member.email ?? member.user_id },
        )}
      </p>
    </Form>
  );
}
