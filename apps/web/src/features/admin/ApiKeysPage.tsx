import { Fragment, useEffect, useId, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { useIntl } from "react-intl";

import { useAccount } from "../../auth/AuthProvider";
import type { Permission } from "../../auth/me";
import { Badge, Button, Card, cx, focusRing, TextField, type BadgeTone } from "../../design-system";
import { ActionForm } from "../../lib/ActionForm";
import { ApiError } from "../../lib/apiError";
import { Failure } from "../../lib/Failure";
import { useFormat } from "../../lib/format";
import { MoreButton } from "../../lib/MoreButton";
import { useLoad } from "../../lib/useLoad";
import { usePages } from "../../lib/usePages";
import { listMembers } from "./api";
import {
  createKey,
  isKeyPermission,
  KEY_PERMISSIONS,
  keyError,
  keyState,
  listKeys,
  MAX_DAYS,
  MAX_NAME,
  mayBeMade,
  revokeKey,
  type ApiKey,
  type KeyPermission,
  type KeyState,
} from "./apiKeys";

const PAGE = 50;
const MOST = 1000; // that one request of the API reads
const COLUMNS = ["name", "maker", "permissions", "expires", "state", "actions"] as const;
const TONES: Record<KeyState, BadgeTone> = {
  active: "success",
  expired: "warning",
  revoked: "neutral",
};

export interface ApiKeysPageProps {
  /** Whether the reader may read the members, whose addresses stand for their ids. */
  canReadMembers: boolean;
}

/** The API keys of the organization's own systems: makes one, shows it once, and revokes. */
export function ApiKeysPage({ canReadMembers }: ApiKeysPageProps) {
  const intl = useIntl();
  const [open, setOpen] = useState<"new" | { revoke: string }>();
  // The new key's text is in this state only, until the card that shows it is closed or the page is left.
  const [made, setMade] = useState<string>();
  const [revoked, setRevoked] = useState<string>();
  const [sending, setSending] = useState(false); // one at a time: another form would lose the answer
  const [{ round, size }, setList] = useState({ round: 0, size: PAGE });
  const newButton = useRef<HTMLButtonElement>(null);
  const opener = useRef<HTMLElement>(null);
  const said = useRef<HTMLParagraphElement>(null);
  const keys = usePages(
    (cursor) => listKeys(cursor === undefined ? size : PAGE, cursor),
    String(round),
  );
  // As many as one request reads. Of the others, and when this fails, the list shows the ids.
  const read = useLoad(
    async () => (canReadMembers ? (await listMembers(MOST)).items : []),
    String(canReadMembers),
  );
  const makers = new Map(
    (read.kind === "ready" ? read.value : []).map(({ user_id: id, email }) => [id, email ?? id]),
  );
  const listed = keys.state === "loading" ? (keys.before ?? []) : keys.items;
  useEffect(() => {
    if (revoked !== undefined) said.current?.focus(); // the form that had the focus is gone
  }, [revoked]);

  const count = useRef(0);
  useEffect(() => {
    count.current = listed.length;
  }, [listed.length]);

  /** Reads the list again, as far as it was shown. */
  const reload = () => {
    const shown = Math.min(MOST, Math.max(PAGE, count.current));
    setList((before) => ({ round: before.round + 1, size: shown }));
  };
  const show = (next: typeof open, from: HTMLElement) => {
    opener.current = from;
    setRevoked(undefined);
    setOpen(next);
  };
  const send: Send = async (request) => {
    setSending(true);
    try {
      return await request();
    } finally {
      setSending(false);
    }
  };
  const close = () => {
    setOpen(undefined);
    opener.current?.focus();
  };

  return (
    <div className="flex max-w-6xl flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-semibold">
          {intl.formatMessage({ id: "admin.apiKeys.title" })}
        </h1>
        <Button
          ref={newButton}
          disabled={sending || made !== undefined} // another key would take the place of the one shown
          aria-expanded={open === "new"}
          onClick={(event) => {
            show("new", event.currentTarget);
          }}
        >
          {intl.formatMessage({ id: "admin.apiKeys.new" })}
        </Button>
      </div>
      <p>{intl.formatMessage({ id: "admin.apiKeys.about" })}</p>
      <p ref={said} role="status" tabIndex={-1} className="focus:outline-none">
        {revoked !== undefined &&
          intl.formatMessage({ id: "admin.apiKeys.revoked" }, { name: revoked })}
      </p>
      {made !== undefined && (
        <MadeKey
          text={made}
          onClose={() => {
            flushSync(() => {
              setMade(undefined);
            });
            newButton.current?.focus(); // enabled again
          }}
        />
      )}
      {open === "new" && (
        <Card title={intl.formatMessage({ id: "admin.apiKeys.new" })}>
          <NewKeyForm
            send={send}
            onMade={(text) => {
              setOpen(undefined);
              setMade(text);
              reload();
            }}
            onLost={reload}
            onClose={close}
          />
        </Card>
      )}
      {keys.state === "loading" && listed.length === 0 && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {keys.state === "failed" && (
        <Failure code={keys.code ?? "unexpected"} message={keyError} onRetry={reload} />
      )}
      {keys.state === "ready" && listed.length === 0 && (
        <p role="status">{intl.formatMessage({ id: "admin.apiKeys.none" })}</p>
      )}
      {listed.length > 0 && (
        <Card>
          <Table
            keys={listed}
            makers={makers}
            busy={sending}
            send={send}
            revoking={typeof open === "object" ? open.revoke : undefined}
            onRevoke={(key, from) => {
              show({ revoke: key.id }, from);
            }}
            onRevoked={(key) => {
              setOpen(undefined);
              setRevoked(key.name);
              reload();
            }}
            onClose={close}
          />
          <MoreButton pages={keys} message={keyError} />
        </Card>
      )}
    </div>
  );
}

/** Makes a request while the page offers no other. */
type Send = <T>(request: () => Promise<T>) => Promise<T>;

interface MadeKeyProps {
  text: string;
  onClose: () => void;
}

/** The new key, this once. Text and not a field, which a browser could fill in again or remember. */
function MadeKey({ text, onClose }: MadeKeyProps) {
  const intl = useIntl();
  const [copied, setCopied] = useState<"copied" | "notCopied">();
  const card = useRef<HTMLElement>(null);
  const label = useId();
  const warning = useId();
  useEffect(() => {
    card.current?.focus();
  }, []);
  useEffect(() => {
    // A browser can keep the page as it was, to go back to.
    window.addEventListener("pagehide", onClose);
    return () => {
      window.removeEventListener("pagehide", onClose);
    };
  }, [onClose]);
  return (
    <Card
      ref={card}
      tabIndex={-1}
      aria-describedby={warning}
      title={intl.formatMessage({ id: "admin.apiKeys.made" })}
      className="focus:outline-none"
    >
      <div className="flex flex-col gap-3">
        <p id={warning} className="font-medium">
          {intl.formatMessage({ id: "admin.apiKeys.once" })}
        </p>
        <div>
          <p id={label} className="font-medium">
            {intl.formatMessage({ id: "admin.apiKeys.key" })}
          </p>
          <code aria-labelledby={label} role="group" className="wrap-anywhere select-all">
            {text}
          </code>
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <Button
            onClick={() => {
              setCopied(undefined);
              void copy(text).then((done) => {
                setCopied(done ? "copied" : "notCopied");
              });
            }}
          >
            {intl.formatMessage({ id: "admin.apiKeys.copy" })}
          </Button>
          <Button variant="secondary" onClick={onClose}>
            {intl.formatMessage({ id: "admin.apiKeys.kept" })}
          </Button>
          <p role="status">
            {copied !== undefined && intl.formatMessage({ id: `admin.apiKeys.${copied}` })}
          </p>
        </div>
      </div>
    </Card>
  );
}

/** Whether the clipboard took the text: the browser can refuse, and has none outside https. */
async function copy(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}

interface NewKeyFormProps {
  send: Send;
  onMade: (text: string) => void;
  /** No answer came, so a key may be there that nobody saw. */
  onLost: () => void;
  onClose: () => void;
}

function NewKeyForm({ send, onMade, onLost, onClose }: NewKeyFormProps) {
  const intl = useIntl();
  const { me } = useAccount();
  const id = useId();
  const offered = KEY_PERMISSIONS.filter((permission) => me.permissions.includes(permission));
  const [name, setName] = useState("");
  const [permissions, setPermissions] = useState<KeyPermission[]>([]);
  const [days, setDays] = useState(String(MAX_DAYS));
  const [missing, setMissing] = useState({ name: false, permissions: false, days: false });
  const [code, setCode] = useState<string>();

  async function submit() {
    const lasts = Number(days);
    const lacks = {
      name: name.trim() === "",
      permissions: permissions.length === 0,
      days: !Number.isInteger(lasts) || lasts < 1 || lasts > MAX_DAYS,
    };
    setMissing(lacks);
    setCode(undefined);
    if (lacks.name || lacks.permissions || lacks.days) return;
    try {
      const key = { name: name.trim(), permissions, expires_in_days: lasts };
      onMade(await send(() => createKey(key)));
    } catch (error) {
      if (mayBeMade(error)) {
        setCode("may_be_made");
        onLost();
      } else setCode((error as ApiError).code);
    }
  }

  return (
    <ActionForm
      message={keyError}
      label={intl.formatMessage({ id: "admin.apiKeys.new" })}
      action={intl.formatMessage({ id: "admin.apiKeys.make" })}
      code={code}
      onSubmit={submit}
      onClose={onClose}
    >
      <TextField
        label={intl.formatMessage({ id: "admin.apiKeys.name" })}
        hint={intl.formatMessage({ id: "admin.apiKeys.nameHint" })}
        autoComplete="off"
        maxLength={MAX_NAME}
        value={name}
        error={missing.name ? intl.formatMessage({ id: "admin.apiKeys.noName" }) : undefined}
        onChange={(event) => {
          setName(event.target.value);
        }}
      />
      <fieldset aria-describedby={missing.permissions ? `${id}-missing` : undefined}>
        <legend className="mb-2 text-sm font-medium">
          {intl.formatMessage({ id: "admin.apiKeys.permissions" })}
        </legend>
        <ul className="flex flex-col gap-2">
          {offered.map((permission) => (
            <li key={permission} className="flex items-start gap-2">
              <input
                id={`${id}-${permission}`}
                type="checkbox"
                className={cx("mt-1 accent-accent", focusRing)}
                checked={permissions.includes(permission)}
                onChange={(event) => {
                  const { checked } = event.target;
                  setPermissions((before) =>
                    offered.filter((one) => (one === permission ? checked : before.includes(one))),
                  );
                }}
              />
              <label htmlFor={`${id}-${permission}`} className="text-sm">
                {intl.formatMessage({ id: `admin.permission.${permission}` })}
              </label>
            </li>
          ))}
        </ul>
        {missing.permissions && (
          <p id={`${id}-missing`} role="alert" className="mt-2 text-sm font-medium text-danger">
            {intl.formatMessage({ id: "admin.apiKeys.noPermission" })}
          </p>
        )}
      </fieldset>
      <TextField
        label={intl.formatMessage({ id: "admin.apiKeys.days" })}
        type="number"
        min={1}
        max={MAX_DAYS}
        value={days}
        error={
          missing.days
            ? intl.formatMessage({ id: "admin.apiKeys.badDays" }, { most: MAX_DAYS })
            : undefined
        }
        onChange={(event) => {
          setDays(event.target.value);
        }}
      />
    </ActionForm>
  );
}

interface TableProps {
  keys: ApiKey[];
  /** The address of each member, by id. */
  makers: ReadonlyMap<string, string>;
  busy: boolean;
  send: Send;
  /** The id of the key whose confirmation is open. */
  revoking: string | undefined;
  onRevoke: (key: ApiKey, from: HTMLElement) => void;
  onRevoked: (key: ApiKey) => void;
  onClose: () => void;
}

function Table({ keys, makers, busy, send, revoking, onRevoke, onRevoked, onClose }: TableProps) {
  const intl = useIntl();
  const { date } = useFormat();
  const [now] = useState(() => Date.now());
  const permissionName = (permission: Permission) =>
    isKeyPermission(permission)
      ? intl.formatMessage({ id: `admin.permission.${permission}` })
      : permission;
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead className="text-left text-fg-muted">
          <tr>
            {COLUMNS.map((name) => (
              <th key={name} scope="col" className="pr-3">
                {intl.formatMessage({ id: `admin.apiKeys.${name}` })}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {keys.map((key) => {
            const state = keyState(key, now);
            return (
              <Fragment key={key.id}>
                <tr className="border-t border-line-subtle align-top">
                  <th scope="row" className="py-2 pr-3 text-left font-normal wrap-anywhere">
                    {key.name}
                  </th>
                  <td className="py-2 pr-3 wrap-anywhere">
                    {makers.get(key.created_by) ?? key.created_by}
                  </td>
                  <td className="py-2 pr-3">
                    {intl.formatList(key.permissions.map(permissionName))}
                  </td>
                  <td className="py-2 pr-3">{date(new Date(key.expires_at))}</td>
                  <td className="py-2 pr-3">
                    <Badge tone={TONES[state]}>
                      {intl.formatMessage({ id: `admin.apiKeys.state.${state}` })}
                    </Badge>
                  </td>
                  <td className="py-2">
                    {state === "active" && (
                      <Button
                        size="sm"
                        variant="secondary"
                        disabled={busy}
                        aria-label={intl.formatMessage(
                          { id: "admin.apiKeys.revokeOne" },
                          { name: key.name },
                        )}
                        onClick={(event) => {
                          onRevoke(key, event.currentTarget);
                        }}
                      >
                        {intl.formatMessage({ id: "admin.apiKeys.revoke" })}
                      </Button>
                    )}
                  </td>
                </tr>
                {revoking === key.id && (
                  <tr>
                    <td colSpan={COLUMNS.length} className="py-3">
                      <RevokeForm
                        apiKey={key}
                        send={send}
                        onRevoked={() => {
                          onRevoked(key);
                        }}
                        onClose={onClose}
                      />
                    </td>
                  </tr>
                )}
              </Fragment>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

interface RevokeFormProps {
  apiKey: ApiKey;
  send: Send;
  onRevoked: () => void;
  onClose: () => void;
}

function RevokeForm({ apiKey, send, onRevoked, onClose }: RevokeFormProps) {
  const intl = useIntl();
  const [code, setCode] = useState<string>();
  return (
    <ActionForm
      message={keyError}
      danger
      label={intl.formatMessage({ id: "admin.apiKeys.revokeOne" }, { name: apiKey.name })}
      action={intl.formatMessage({ id: "admin.apiKeys.revoke" })}
      code={code}
      onSubmit={async () => {
        setCode(undefined);
        try {
          await send(() => revokeKey(apiKey.id));
        } catch (error) {
          setCode(error instanceof ApiError ? error.code : "unexpected");
          return;
        }
        onRevoked();
      }}
      onClose={onClose}
    >
      <p>{intl.formatMessage({ id: "admin.apiKeys.confirm" }, { name: apiKey.name })}</p>
    </ActionForm>
  );
}
