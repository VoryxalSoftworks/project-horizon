import { useEffect, useId, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { useIntl } from "react-intl";
import {
  ActionForm,
  ApiError,
  Failure,
  MoreButton,
  useFormat,
  useLoad,
  usePages,
  type Loaded,
} from "@horizon/web-kit/lib";
import { Badge, Button, Card, TextField } from "@horizon/web-kit/design-system";

import { keyError, MAX_DAYS, MAX_NAME, mayBeMade, revokeKey } from "../apiKeys";
import { copy, MadeKey } from "../MadeKey";
import {
  afterRevoking,
  directoryAddress,
  endOf,
  listWithAccess,
  makeDirectoryKey,
  MOST_KEYS,
  newKeyError,
  readKeys,
  readPeople,
  reasonMessage,
  type ProvisioningKey,
  type ProvisioningKeys,
} from "./provisioning";

/** What was read last, also while it is read again: what has the focus stays on the page. */
function useKept<T>(loaded: Loaded<T>): T | undefined {
  const [kept, setKept] = useState<T>();
  if (loaded.kind === "ready" && loaded.value !== kept) setKept(loaded.value);
  return loaded.kind === "ready" ? loaded.value : kept;
}

/** A date and a time, short. */
function useMoment(): (value: string) => string {
  const intl = useIntl();
  return (value) => intl.formatDate(value, { dateStyle: "short", timeStyle: "short" });
}

export interface ProvisioningCardProps {
  /** Whether the organization proved a domain: only people of one are provisioned. */
  domainProven: boolean;
}

/** The organization's directory, which says over SCIM who joins and who leaves: its address and keys, how many people
 * it lists, and who still has access that it shut out. */
export function ProvisioningCard({ domainProven }: ProvisioningCardProps) {
  const intl = useIntl();
  const [round, setRound] = useState(0); // each reads everything again
  const keys = useLoad(readKeys, String(round));
  const known = useKept(keys);
  const reload = () => {
    setRound((before) => before + 1);
  };
  return (
    <Card
      title={intl.formatMessage({ id: "admin.directory.title" })}
      actions={
        <Button size="sm" variant="secondary" onClick={reload}>
          {intl.formatMessage({ id: "admin.directory.refresh" })}
        </Button>
      }
    >
      <div className="flex flex-col gap-5">
        <p>{intl.formatMessage({ id: "admin.directory.about" })}</p>
        {!domainProven && (
          <p className="font-medium">{intl.formatMessage({ id: "admin.directory.noDomain" })}</p>
        )}
        <Address />
        {keys.kind === "failed" && <Failure code={keys.code} message={keyError} onRetry={reload} />}
        <p role="status">
          {keys.kind === "loading" && intl.formatMessage({ id: "common.loading" })}
        </p>
        {known !== undefined && <Keys known={known} onChanged={reload} />}
        <People round={round} lastCall={known?.last_called_at} onRetry={reload} />
      </div>
    </Card>
  );
}

function Address() {
  const intl = useIntl();
  const [copied, setCopied] = useState<"addressCopied" | "addressNotCopied">();
  const label = useId();
  const address = directoryAddress();
  return (
    <div className="flex flex-col gap-2">
      <p id={label} className="font-medium">
        {intl.formatMessage({ id: "admin.directory.address" })}
      </p>
      <div className="flex flex-wrap items-center gap-3">
        <code role="group" aria-labelledby={label} className="wrap-anywhere select-all">
          {address}
        </code>
        <Button
          size="sm"
          variant="secondary"
          onClick={() => {
            setCopied(undefined);
            void copy(address).then((done) => {
              setCopied(done ? "addressCopied" : "addressNotCopied");
            });
          }}
        >
          {intl.formatMessage({ id: "admin.directory.copyAddress" })}
        </Button>
        <p role="status">
          {copied !== undefined && intl.formatMessage({ id: `admin.directory.${copied}` })}
        </p>
      </div>
      <p className="text-sm text-fg-muted">
        {intl.formatMessage({ id: "admin.directory.addressHint" })}{" "}
        {intl.formatMessage({ id: "admin.directory.groupsOff" })}
      </p>
    </div>
  );
}

interface KeysProps {
  known: ProvisioningKeys;
  /** A key was made or revoked, or may have been. */
  onChanged: () => void;
}

function Keys({ known, onChanged }: KeysProps) {
  const intl = useIntl();
  const { date } = useFormat();
  const moment = useMoment();
  const [open, setOpen] = useState<"new" | { revoke: string }>();
  // The new key's text is in this state only, until the card that shows it is closed or the page is left.
  const [made, setMade] = useState<string>();
  const [revoked, setRevoked] = useState<string>();
  const newButton = useRef<HTMLButtonElement>(null);
  const opener = useRef<HTMLElement>(null);
  const said = useRef<HTMLParagraphElement>(null);
  const full = useId();
  const { keys, last_ended: ended } = known;
  const isFull = keys.length >= MOST_KEYS;
  useEffect(() => {
    if (revoked !== undefined) said.current?.focus(); // the form that had the focus is gone
  }, [revoked]);

  const show = (next: typeof open, from: HTMLElement) => {
    opener.current = from;
    setRevoked(undefined);
    setOpen(next);
  };
  const close = () => {
    setOpen(undefined);
    opener.current?.focus();
  };

  return (
    <section
      aria-label={intl.formatMessage({ id: "admin.directory.keys" })}
      className="flex flex-col gap-3"
    >
      <h3 className="font-semibold">{intl.formatMessage({ id: "admin.directory.keys" })}</h3>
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
            newButton.current?.focus();
          }}
        />
      )}
      {keys.length === 0 &&
        (ended === null ? (
          <p>{intl.formatMessage({ id: "admin.directory.none" })}</p>
        ) : (
          <p role="alert" className="font-medium text-danger">
            {intl.formatMessage(
              { id: "admin.directory.ended" },
              { date: date(new Date(endOf(ended))) },
            )}
          </p>
        ))}
      {keys.length > 1 && <p>{intl.formatMessage({ id: "admin.directory.replaceAbout" })}</p>}
      <ul className="flex flex-col">
        {keys.map((key) => (
          <li key={key.id} className="flex flex-col gap-2 border-t border-line-subtle py-3">
            <div className="flex flex-wrap items-center gap-3">
              <span className="font-medium wrap-anywhere">{key.name}</span>
              <span>
                {intl.formatMessage(
                  { id: "admin.directory.ends" },
                  { date: date(new Date(key.expires_at)) },
                )}
              </span>
              {key.ends_soon && (
                <Badge tone="warning">
                  {intl.formatMessage({ id: "admin.directory.endsSoon" })}
                </Badge>
              )}
              <Button
                size="sm"
                variant="secondary"
                aria-label={intl.formatMessage(
                  { id: "admin.apiKeys.revokeOne" },
                  { name: key.name },
                )}
                onClick={(event) => {
                  show({ revoke: key.id }, event.currentTarget);
                }}
              >
                {intl.formatMessage({ id: "admin.apiKeys.revoke" })}
              </Button>
            </div>
            <p className="text-sm text-fg-muted">
              {intl.formatMessage({ id: "admin.directory.made" }, { when: moment(key.created_at) })}
            </p>
            <p className="text-sm text-fg-muted">
              {key.last_used_at === null
                ? intl.formatMessage({ id: "admin.directory.unused" })
                : intl.formatMessage(
                    { id: "admin.directory.used" },
                    { when: moment(key.last_used_at) },
                  )}
            </p>
            {typeof open === "object" && open.revoke === key.id && (
              <RevokeForm
                apiKey={key}
                follows={afterRevoking(key, keys)}
                onRevoked={() => {
                  setOpen(undefined);
                  setRevoked(key.name);
                  onChanged();
                }}
                onClose={close}
              />
            )}
          </li>
        ))}
      </ul>
      <div className="flex flex-wrap items-center gap-3">
        <Button
          ref={newButton}
          size="sm"
          // Not `disabled`: a keyboard still finds it, and hears why.
          aria-disabled={isFull || made !== undefined}
          aria-describedby={isFull ? full : undefined}
          className={isFull || made !== undefined ? "opacity-50" : undefined}
          aria-expanded={open === "new"}
          onClick={(event) => {
            if (!isFull && made === undefined) show("new", event.currentTarget);
          }}
        >
          {intl.formatMessage({
            id: keys.length === 0 ? "admin.directory.make" : "admin.directory.replace",
          })}
        </Button>
        {isFull && (
          <p id={full} className="text-sm text-fg-muted">
            {intl.formatMessage({ id: "admin.directory.full" })}
          </p>
        )}
      </div>
      {open === "new" && (
        <NewKeyForm
          replaces={keys.length > 0}
          onMade={(text) => {
            setOpen(undefined);
            setMade(text);
            onChanged();
          }}
          onLost={onChanged}
          onClose={close}
        />
      )}
    </section>
  );
}

interface NewKeyFormProps {
  /** Whether another key works already. */
  replaces: boolean;
  onMade: (text: string) => void;
  /** No answer came, so a key may be there that nobody saw. */
  onLost: () => void;
  onClose: () => void;
}

function NewKeyForm({ replaces, onMade, onLost, onClose }: NewKeyFormProps) {
  const intl = useIntl();
  const [name, setName] = useState(() => intl.formatMessage({ id: "admin.directory.defaultName" }));
  const [days, setDays] = useState(String(MAX_DAYS));
  const [lacks, setLacks] = useState({ name: false, days: false });
  const [code, setCode] = useState<string>();
  const title = intl.formatMessage({
    id: replaces ? "admin.directory.replace" : "admin.directory.make",
  });

  async function submit() {
    const lasts = Number(days);
    const flaws = {
      name: name.trim() === "",
      days: !Number.isInteger(lasts) || lasts < 1 || lasts > MAX_DAYS,
    };
    setLacks(flaws);
    setCode(undefined);
    if (flaws.name || flaws.days) return;
    try {
      onMade(await makeDirectoryKey(name.trim(), lasts));
    } catch (error) {
      if (mayBeMade(error)) {
        setCode("may_be_made");
        onLost();
      } else setCode((error as ApiError).code);
    }
  }

  return (
    <ActionForm
      message={newKeyError}
      label={title}
      action={intl.formatMessage({ id: "admin.apiKeys.make" })}
      code={code}
      onSubmit={submit}
      onClose={onClose}
    >
      {replaces && <p>{intl.formatMessage({ id: "admin.directory.replaceAbout" })}</p>}
      <TextField
        label={intl.formatMessage({ id: "admin.apiKeys.name" })}
        autoComplete="off"
        maxLength={MAX_NAME}
        value={name}
        error={lacks.name ? intl.formatMessage({ id: "admin.apiKeys.noName" }) : undefined}
        onChange={(event) => {
          setName(event.target.value);
        }}
      />
      <TextField
        label={intl.formatMessage({ id: "admin.apiKeys.days" })}
        hint={intl.formatMessage({ id: "admin.directory.daysHint" }, { most: MAX_DAYS })}
        type="number"
        min={1}
        max={MAX_DAYS}
        value={days}
        error={
          lacks.days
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

interface RevokeFormProps {
  apiKey: ProvisioningKey;
  follows: ReturnType<typeof afterRevoking>;
  onRevoked: () => void;
  onClose: () => void;
}

function RevokeForm({ apiKey, follows, onRevoked, onClose }: RevokeFormProps) {
  const intl = useIntl();
  const [code, setCode] = useState<string>();
  return (
    <ActionForm
      danger
      message={keyError}
      label={intl.formatMessage({ id: "admin.apiKeys.revokeOne" }, { name: apiKey.name })}
      action={intl.formatMessage({ id: "admin.apiKeys.revoke" })}
      code={code}
      onSubmit={async () => {
        setCode(undefined);
        try {
          await revokeKey(apiKey.id);
        } catch (error) {
          setCode(error instanceof ApiError ? error.code : "unexpected");
          return;
        }
        onRevoked();
      }}
      onClose={onClose}
    >
      <p>
        {intl.formatMessage({ id: `admin.directory.confirm.${follows}` }, { name: apiKey.name })}
      </p>
    </ActionForm>
  );
}

interface PeopleProps {
  round: number;
  /** Undefined while the keys are not known. */
  lastCall: string | null | undefined;
  onRetry: () => void;
}

function People({ round, lastCall, onRetry }: PeopleProps) {
  const intl = useIntl();
  const { number } = useFormat();
  const moment = useMoment();
  const loaded = useLoad(readPeople, String(round));
  const people = useKept(loaded);
  if (loaded.kind === "failed")
    return <Failure code={loaded.code} message={keyError} onRetry={onRetry} />;
  if (people === undefined) return null;
  const rows = [
    ["admin.directory.provisioned", people.provisioned],
    ["admin.directory.active", people.active],
    ["admin.directory.inactive", people.inactive],
    ["admin.directory.withAccess", people.with_access],
  ] as const;
  return (
    <section
      aria-label={intl.formatMessage({ id: "admin.directory.people" })}
      className="flex flex-col gap-3"
    >
      <h3 className="font-semibold">{intl.formatMessage({ id: "admin.directory.people" })}</h3>
      <dl className="grid gap-x-4 gap-y-1 sm:grid-cols-[auto_1fr]">
        {lastCall !== undefined && (
          <>
            <dt className="font-medium">
              {intl.formatMessage({ id: "admin.directory.lastCall" })}
            </dt>
            <dd>
              {lastCall === null
                ? intl.formatMessage({ id: "admin.directory.never" })
                : moment(lastCall)}
            </dd>
          </>
        )}
        {rows.map(([id, count]) => (
          <div key={id} className="contents">
            <dt className="font-medium">{intl.formatMessage({ id })}</dt>
            <dd>{number(count)}</dd>
          </div>
        ))}
      </dl>
      {people.with_access > 0 ? (
        <WithAccess round={round} onRetry={onRetry} />
      ) : (
        people.inactive > 0 && <p>{intl.formatMessage({ id: "admin.directory.nobody" })}</p>
      )}
      {people.provisioned > 0 && (
        <p className="text-sm text-fg-muted">
          {intl.formatMessage({ id: "admin.directory.limit" })}
        </p>
      )}
    </section>
  );
}

const COLUMNS = ["person", "asked", "why"] as const;

/** Who is inactive or deleted at the directory and still has access. */
function WithAccess({ round, onRetry }: { round: number; onRetry: () => void }) {
  const intl = useIntl();
  const moment = useMoment();
  const pages = usePages(listWithAccess, String(round));
  const listed = pages.state === "loading" ? (pages.before ?? []) : pages.items;
  if (pages.state === "failed")
    return <Failure code={pages.code ?? "unexpected"} message={keyError} onRetry={onRetry} />;
  if (listed.length === 0) return null;
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <caption className="mb-2 text-left font-medium">
          {intl.formatMessage({ id: "admin.directory.withAccess" })}
        </caption>
        <thead className="text-left text-fg-muted">
          <tr>
            {COLUMNS.map((name) => (
              <th key={name} scope="col" className="pr-3">
                {intl.formatMessage({ id: `admin.directory.${name}` })}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {listed.map((person) => (
            <tr key={person.id} className="border-t border-line-subtle align-top">
              <th scope="row" className="py-2 pr-3 text-left font-normal wrap-anywhere">
                {person.email ?? intl.formatMessage({ id: "admin.directory.noAddress" })}
                {person.name !== null && <div className="text-fg-muted">{person.name}</div>}
                {person.deleted && (
                  <div className="text-fg-muted">
                    {intl.formatMessage({ id: "admin.directory.deleted" })}
                  </div>
                )}
              </th>
              <td className="py-2 pr-3">{moment(person.asked_at)}</td>
              <td className="py-2">{intl.formatMessage({ id: reasonMessage(person.reason) })}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <MoreButton pages={pages} message={keyError} />
    </div>
  );
}
