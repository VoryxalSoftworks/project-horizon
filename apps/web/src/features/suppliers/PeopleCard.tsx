import { useEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";
import { Badge, Button, Card, SelectField, TextField } from "@horizon/web-kit/design-system";
import { ActionForm, Failure, MoreButton, useFormat, usePages } from "@horizon/web-kit/lib";

import {
  endPerson,
  invitePerson,
  listPeople,
  renewPerson,
  type Invitation,
  type Person,
  type Supplier,
} from "./api";
import { Confirm } from "./Confirm";
import { PERSON_TONES, supplierError } from "./messages";
import { codeOf, useAsking, useOnce } from "./requests";
import { Said } from "./Said";

/** How long the list waits to look again at an invitation that is being sent, and how many times. */
export const LOOK_MS = 5_000;
const LOOKS = 12;
const COLUMNS = ["email", "state", "until", "actions"] as const;

/** Who comes in for a supplier. Only who may let them in sees it: it has their addresses. */
export function PeopleCard({ supplier }: { supplier: Supplier }) {
  const intl = useIntl();
  const [{ round, looks }, setReading] = useState({ round: 0, looks: 0 });
  const [inviting, setInviting] = useState(false);
  const [ending, setEnding] = useState<Person>();
  const [said, setSaid] = useState<{ words: string; turn: number }>();
  const inviteButton = useRef<HTMLButtonElement>(null);
  const opener = useRef<HTMLElement>(null);
  const renewing = useAsking();
  const pages = usePages((cursor) => listPeople(supplier.id, cursor), String(round));
  const people = pages.state === "loading" ? (pages.before ?? []) : pages.items;
  const isBeingInvited = people.some(({ state }) => state === "inviting");

  useEffect(() => {
    if (!isBeingInvited || looks >= LOOKS) return;
    const timer = setTimeout(() => {
      setReading((before) => ({ round: before.round + 1, looks: before.looks + 1 }));
    }, LOOK_MS);
    return () => {
      clearTimeout(timer);
    };
  }, [isBeingInvited, looks]);

  const reload = () => {
    setReading((before) => ({ round: before.round + 1, looks: 0 }));
  };
  const changed = (words: string) => {
    setSaid((before) => ({ words, turn: (before?.turn ?? 0) + 1 }));
    reload();
  };
  return (
    <Card
      title={intl.formatMessage({ id: "suppliers.people.title" })}
      actions={
        <Button
          ref={inviteButton}
          size="sm"
          aria-expanded={inviting}
          onClick={() => {
            setInviting(true);
          }}
        >
          {intl.formatMessage({ id: "suppliers.people.invite" })}
        </Button>
      }
    >
      <div className="flex flex-col gap-4">
        <p className="text-fg-muted">{intl.formatMessage({ id: "suppliers.people.about" })}</p>
        {inviting && (
          <InviteForm
            supplier={supplier}
            onInvited={(email) => {
              setInviting(false);
              changed(intl.formatMessage({ id: "suppliers.people.invited" }, { email }));
            }}
            onClose={() => {
              setInviting(false);
              inviteButton.current?.focus();
            }}
          />
        )}
        <Said text={said?.words} turn={said?.turn} />
        {renewing.code !== undefined && (
          <p role="alert" className="font-medium text-danger">
            {intl.formatMessage({ id: supplierError(renewing.code) })}
          </p>
        )}
        {pages.state === "loading" && people.length === 0 && (
          <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
        )}
        {pages.state === "failed" && (
          <Failure code={pages.code ?? "unexpected"} message={supplierError} onRetry={reload} />
        )}
        {pages.state === "ready" && people.length === 0 && (
          <p>{intl.formatMessage({ id: "suppliers.people.none" })}</p>
        )}
        {people.length > 0 && (
          <PeopleTable
            people={people}
            onRenew={(person) => {
              renewing.ask(async () => {
                await renewPerson(supplier.id, person.id);
                changed(
                  intl.formatMessage(
                    { id: "suppliers.people.renewed" },
                    { email: person.email ?? "" },
                  ),
                );
              });
            }}
            onEnd={(person, from) => {
              opener.current = from;
              setEnding(person);
            }}
          />
        )}
        <MoreButton pages={pages} message={supplierError} />
      </div>
      {ending !== undefined && (
        <Confirm
          danger
          title={intl.formatMessage(
            { id: "suppliers.people.endAsk" },
            { email: ending.email ?? "" },
          )}
          action={intl.formatMessage({ id: "suppliers.people.end" })}
          onConfirm={async () => {
            await endPerson(supplier.id, ending.id);
            opener.current = null; // its button goes: the words that say what happened have the focus
            setEnding(undefined);
            changed(
              intl.formatMessage(
                { id: "suppliers.people.endedSaid" },
                { email: ending.email ?? "" },
              ),
            );
          }}
          onClose={(isUnsure) => {
            setEnding(undefined);
            if (isUnsure) reload();
          }}
          onReturnFocus={() => {
            opener.current?.focus();
          }}
        >
          <p>{intl.formatMessage({ id: "suppliers.people.endAbout" })}</p>
        </Confirm>
      )}
    </Card>
  );
}

interface PeopleTableProps {
  people: readonly Person[];
  onRenew: (person: Person) => void;
  onEnd: (person: Person, from: HTMLElement) => void;
}

function PeopleTable({ people, onRenew, onEnd }: PeopleTableProps) {
  const intl = useIntl();
  const { date } = useFormat();
  return (
    <div className="overflow-x-auto">
      <table
        aria-label={intl.formatMessage({ id: "suppliers.people.title" })}
        className="w-full text-sm"
      >
        <thead className="text-left text-fg-muted">
          <tr>
            {COLUMNS.map((name) => (
              <th key={name} scope="col" className="pr-3">
                {intl.formatMessage({ id: `suppliers.people.column.${name}` })}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {people.map((person) => {
            const email = person.email ?? intl.formatMessage({ id: "suppliers.people.forgotten" });
            const isOver = person.state === "ended" || person.state === "failed";
            return (
              <tr key={person.id} className="border-t border-line-subtle align-top">
                <th scope="row" className="py-2 pr-3 text-left font-normal wrap-anywhere">
                  {email}
                </th>
                <td className="py-2 pr-3">
                  <Badge tone={PERSON_TONES[person.state]}>
                    {intl.formatMessage({ id: `suppliers.people.state.${person.state}` })}
                  </Badge>
                </td>
                <td className="py-2 pr-3 tabular-nums">
                  {date(new Date(person.ended_at ?? person.ends_at))}
                </td>
                <td className="py-2">
                  {!isOver && (
                    <div className="flex flex-wrap gap-2">
                      {person.state === "active" && (
                        <Button
                          size="sm"
                          variant="secondary"
                          aria-label={intl.formatMessage(
                            { id: "suppliers.people.renewOf" },
                            { email },
                          )}
                          onClick={() => {
                            onRenew(person);
                          }}
                        >
                          {intl.formatMessage({ id: "suppliers.people.renew" })}
                        </Button>
                      )}
                      <Button
                        size="sm"
                        variant="secondary"
                        aria-label={intl.formatMessage({ id: "suppliers.people.endOf" }, { email })}
                        onClick={(event) => {
                          onEnd(person, event.currentTarget);
                        }}
                      >
                        {intl.formatMessage({ id: "suppliers.people.end" })}
                      </Button>
                    </div>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

interface InviteFormProps {
  supplier: Supplier;
  onInvited: (email: string) => void;
  onClose: () => void;
}

function InviteForm({ supplier, onInvited, onClose }: InviteFormProps) {
  const intl = useIntl();
  const once = useOnce();
  const [email, setEmail] = useState("");
  const [locale, setLocale] = useState<Invitation["locale"]>("pt-BR");
  const [isWrong, setIsWrong] = useState(false);
  const [code, setCode] = useState<string>();

  async function submit() {
    const address = email.trim();
    const wrong = !/^\S+@\S+\.\S+$/.test(address);
    setIsWrong(wrong);
    setCode(undefined);
    if (wrong) return;
    const invitation = { email: address, locale };
    try {
      await once(invitation, (key) => invitePerson(supplier.id, invitation, key));
      onInvited(address);
    } catch (error) {
      setCode(codeOf(error));
    }
  }

  return (
    <ActionForm
      label={intl.formatMessage({ id: "suppliers.people.invite" })}
      action={intl.formatMessage({ id: "suppliers.people.send" })}
      code={code}
      message={supplierError}
      onSubmit={submit}
      onClose={onClose}
    >
      <p>{intl.formatMessage({ id: "suppliers.people.inviteAbout" }, { name: supplier.name })}</p>
      <TextField
        label={intl.formatMessage({ id: "suppliers.people.column.email" })}
        type="email"
        autoComplete="off"
        maxLength={254}
        value={email}
        error={isWrong ? intl.formatMessage({ id: "suppliers.people.badEmail" }) : undefined}
        onChange={(event) => {
          setEmail(event.target.value);
        }}
      />
      <SelectField
        label={intl.formatMessage({ id: "suppliers.people.locale" })}
        value={locale}
        onChange={(chosen) => {
          setLocale(chosen as Invitation["locale"]);
        }}
      >
        <option value="pt-BR">Português (Brasil)</option>
        <option value="en">English</option>
        <option value="es-419">Español (Latinoamérica)</option>
      </SelectField>
    </ActionForm>
  );
}
