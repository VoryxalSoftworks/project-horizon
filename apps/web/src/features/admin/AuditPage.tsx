import { Link } from "@tanstack/react-router";
import { Fragment, useEffect, useRef, useState } from "react";
import { useIntl, type IntlShape } from "react-intl";

import { Badge, Button, Card, TextField } from "../../design-system";
import type { MessageId } from "../../i18n/locales";
import { Failure } from "../../lib/Failure";
import { MoreButton } from "../../lib/MoreButton";
import { SelectField } from "../../lib/SelectField";
import { useLoad } from "../../lib/useLoad";
import { usePages } from "../../lib/usePages";
import { listMembers, type Member } from "./api";
import { filterOf, listEvents, type AuditEvent, type AuditFilter } from "./audit";
import { ACTIONS, actionName, actorName, errorMessage } from "./messages";

export interface AuditPageProps {
  filter: AuditFilter;
  onFilter: (filter: AuditFilter) => void;
  /** Whether the reader may read the members, whose addresses stand for their ids. */
  canReadMembers: boolean;
}

/** What was changed in the organization, by whom and from where. */
export function AuditPage({ filter, onFilter, canReadMembers }: AuditPageProps) {
  const intl = useIntl();
  const results = useRef<HTMLHeadingElement>(null);
  const filters = JSON.stringify(filter);
  const shown = useRef(filters);
  useEffect(() => {
    if (shown.current === filters) return;
    shown.current = filters;
    results.current?.focus(); // what changed the filters, a button or a link, is drawn again
  }, [filters]);
  const [attempt, setAttempt] = useState(0);
  const events = usePages(
    (cursor) => listEvents(filter, cursor),
    JSON.stringify([filter, attempt]),
  );
  // As many as one request reads. Of the others, and when this fails, the log shows the ids.
  const read = useLoad(
    async () => (canReadMembers ? (await listMembers(1000)).items : []),
    String(canReadMembers),
  );
  const members = read.kind === "ready" ? read.value : [];

  return (
    <div className="flex max-w-6xl flex-col gap-4">
      <h1 className="text-2xl font-semibold">{intl.formatMessage({ id: "admin.audit.title" })}</h1>
      <Card title={intl.formatMessage({ id: "admin.audit.filters" })}>
        <Filters key={filters} filter={filter} members={members} onFilter={onFilter} />
      </Card>
      <h2 ref={results} tabIndex={-1} className="text-lg font-semibold focus:outline-none">
        {intl.formatMessage({ id: "admin.audit.results" })}
      </h2>
      {events.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {events.state === "failed" && (
        <Failure
          code={events.code ?? "unexpected"}
          message={refusal}
          onRetry={() => {
            setAttempt((before) => before + 1);
          }}
        />
      )}
      {events.state === "ready" && events.items.length === 0 && (
        <p role="status">{intl.formatMessage({ id: "admin.audit.none" })}</p>
      )}
      {events.items.length > 0 && (
        <Card>
          <Table events={events.items} members={members} />
          <MoreButton pages={events} message={refusal} />
        </Card>
      )}
    </div>
  );
}

/** What is refused here is a filter: the address can say anything. */
function refusal(code: string): MessageId {
  return code === "validation_failed" ? "admin.audit.refused" : errorMessage(code);
}

interface FiltersProps {
  filter: AuditFilter;
  members: Member[];
  onFilter: (filter: AuditFilter) => void;
}

function Filters({ filter, members, onFilter }: FiltersProps) {
  const intl = useIntl();
  const [draft, setDraft] = useState(filter);
  const field = (name: keyof AuditFilter) => ({
    label: intl.formatMessage({ id: `admin.audit.${name}` }),
    value: draft[name] ?? "",
  });
  const change = (name: keyof AuditFilter) => (value: string) => {
    setDraft((before) => ({ ...before, [name]: value }));
  };
  const people = members.map(({ user_id: id, email }) => ({ id, name: email ?? id }));
  if (
    draft.actor !== undefined &&
    draft.actor !== "" &&
    !people.some(({ id }) => id === draft.actor)
  )
    people.push({ id: draft.actor, name: draft.actor }); // someone removed, or a system
  const actions = ACTIONS.map((action) => ({ action, name: actionName(intl, action) }));
  if (draft.action !== undefined && draft.action !== "" && !ACTIONS.includes(draft.action))
    actions.push({ action: draft.action, name: draft.action });
  const any = <option value="">{intl.formatMessage({ id: "admin.audit.any" })}</option>;

  return (
    <form
      className="flex flex-col gap-4"
      onSubmit={(event) => {
        event.preventDefault();
        onFilter(filterOf({ ...draft, target: draft.target?.trim() }));
      }}
    >
      <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-3">
        {(["from", "to"] as const).map((name) => (
          <TextField
            key={name}
            {...field(name)}
            type="date"
            min="2000-01-01"
            max="2099-12-31"
            onChange={(event) => {
              change(name)(event.target.value);
            }}
          />
        ))}
        <SelectField {...field("action")} onChange={change("action")}>
          {any}
          {actions
            .sort((one, other) => one.name.localeCompare(other.name, intl.locale))
            .map(({ action, name }) => (
              <option key={action} value={action}>
                {name}
              </option>
            ))}
        </SelectField>
        <SelectField {...field("actor")} onChange={change("actor")}>
          {any}
          {people.map(({ id, name }) => (
            <option key={id} value={id}>
              {name}
            </option>
          ))}
        </SelectField>
        <TextField
          {...field("target")}
          maxLength={255}
          onChange={(event) => {
            change("target")(event.target.value);
          }}
        />
      </div>
      <div className="flex flex-wrap gap-3">
        <Button type="submit">{intl.formatMessage({ id: "admin.audit.apply" })}</Button>
        <Button
          variant="secondary"
          onClick={() => {
            setDraft({});
            onFilter({});
          }}
        >
          {intl.formatMessage({ id: "admin.audit.clear" })}
        </Button>
      </div>
    </form>
  );
}

const COLUMNS = ["when", "who", "what", "on"] as const;

function Table({ events, members }: { events: AuditEvent[]; members: Member[] }) {
  const intl = useIntl();
  const [open, setOpen] = useState<string>();
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead className="text-left text-fg-muted">
          <tr>
            {COLUMNS.map((name) => (
              <th key={name} scope="col" className="pr-3">
                {intl.formatMessage({ id: `admin.audit.${name}` })}
              </th>
            ))}
            <th scope="col">{intl.formatMessage({ id: "admin.audit.details" })}</th>
          </tr>
        </thead>
        <tbody>
          {events.map((event) => {
            const expanded = event.id === open;
            const when = whenOf(intl, event);
            const what = actionName(intl, event.action);
            return (
              <Fragment key={event.id}>
                <tr className="border-t border-line-subtle align-top">
                  <td className="py-2 pr-3 whitespace-nowrap">{when}</td>
                  <td className="py-2 pr-3 wrap-anywhere">{whoOf(intl, event, members)}</td>
                  <td className="py-2 pr-3">{what}</td>
                  <td className="py-2 pr-3 wrap-anywhere">
                    {memberOf(event, members)?.email ?? event.target_id}
                  </td>
                  <td className="py-2">
                    <Button
                      size="sm"
                      variant="secondary"
                      aria-expanded={expanded}
                      aria-label={intl.formatMessage(
                        { id: "admin.audit.detailsOf" },
                        {
                          action: intl.formatMessage({
                            id: expanded ? "admin.audit.hide" : "admin.audit.show",
                          }),
                          what,
                          when,
                        },
                      )}
                      onClick={() => {
                        setOpen(expanded ? undefined : event.id);
                      }}
                    >
                      {intl.formatMessage({
                        id: expanded ? "admin.audit.hide" : "admin.audit.show",
                      })}
                    </Button>
                  </td>
                </tr>
                {expanded && (
                  <tr>
                    <td colSpan={COLUMNS.length + 1} className="py-3">
                      <Details event={event} member={memberOf(event, members)} />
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

function whenOf(intl: IntlShape, event: AuditEvent): string {
  return intl.formatDate(event.occurred_at, { dateStyle: "short", timeStyle: "medium" });
}

/** A user by address, while they are a member; anything else by what it is. */
function whoOf(intl: IntlShape, event: AuditEvent, members: Member[]) {
  if (event.actor_type !== "user") return <Badge>{actorName(intl, event.actor_type)}</Badge>;
  return members.find(({ user_id: id }) => id === event.actor_id)?.email ?? event.actor_id;
}

/** The member an event is about. What was asked names them by their id here, and what was done by the one at the
 * identity provider. */
function memberOf({ target_id: target }: AuditEvent, members: Member[]): Member | undefined {
  return members.find(({ id, user_id: user }) => id === target || user === target);
}

/** Everything else the event holds, as it was recorded: names and ids, for whoever looks into it. */
function Details({ event, member }: { event: AuditEvent; member: Member | undefined }) {
  const intl = useIntl();
  const cleared = event.address_cleared ? intl.formatMessage({ id: "admin.audit.cleared" }) : null;
  const recorded: [string, string | number | null][] = [
    [intl.formatMessage({ id: "admin.audit.actionCode" }), event.action],
    [intl.formatMessage({ id: "admin.audit.actorId" }), `${event.actor_type} ${event.actor_id}`],
    [intl.formatMessage({ id: "admin.audit.targetId" }), `${event.target_type} ${event.target_id}`],
    [intl.formatMessage({ id: "admin.audit.ip" }), event.ip ?? cleared],
    [intl.formatMessage({ id: "admin.audit.browser" }), event.user_agent ?? cleared],
    [intl.formatMessage({ id: "admin.audit.request" }), event.request_id],
    ...Object.entries(event.details),
  ];
  return (
    <div className="flex flex-col gap-3">
      <dl className="grid gap-x-4 gap-y-1 md:grid-cols-[max-content_1fr]">
        {recorded.map(([name, value]) => (
          <Fragment key={name}>
            <dt className="text-fg-muted">{name}</dt>
            <dd className="wrap-anywhere">{value ?? "–"}</dd>
          </Fragment>
        ))}
      </dl>
      <p className="flex flex-wrap gap-4">
        {member === undefined ? (
          <See filter={{ target: event.target_id }} id="admin.audit.sameTarget" />
        ) : (
          <>
            <See filter={{ target: member.id }} id="admin.audit.asked" />
            <See filter={{ target: member.user_id }} id="admin.audit.made" />
          </>
        )}
        <See filter={{ actor: event.actor_id }} id="admin.audit.sameActor" />
      </p>
    </div>
  );
}

function See({ filter, id }: { filter: AuditFilter; id: MessageId }) {
  const intl = useIntl();
  return (
    <Link to="/admin/audit" search={filter} className="text-accent underline">
      {intl.formatMessage({ id })}
    </Link>
  );
}
