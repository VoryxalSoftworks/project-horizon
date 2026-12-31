import { Link } from "@tanstack/react-router";
import { type ReactNode, useLayoutEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";
import { Badge, type BadgeTone, Button, Card } from "@horizon/web-kit/design-system";
import { ActionForm, ApiError, Failure, MoreButton, useLoad, usePages } from "@horizon/web-kit/lib";

import type { MessageId } from "../../../i18n/locales";
import { listMembers } from "../api";
import { listAccesses, SEES, supportError, take, type Step, type SupportAccess } from "./api";

const MOST = 1000; // members that one request of the API reads
const TONES: Record<SupportAccess["state"], BadgeTone> = {
  waiting: "warning",
  open: "accent",
  declined: "neutral",
  withdrawn: "neutral",
  unanswered: "neutral",
  ended: "neutral",
};
const LINES = Object.keys(SEES) as (keyof typeof SEES)[];
/** What an access covers, by the version of the list that was approved. */
const COVERS: Partial<Record<number, MessageId>> = {
  1: "admin.support.covers.1",
  2: "admin.support.covers.2",
  3: "admin.support.covers.3",
};
const NOT = ["change", "download", "people", "money"] as const;

export interface SupportAccessPageProps {
  /** Whether the reader may read the members, whose addresses stand for their ids. */
  canReadMembers: boolean;
}

/** What the Horizon team asked to see of the organization: answers a request, ends an open access, and lists the past
 * ones with a way to each read. */
export function SupportAccessPage({ canReadMembers }: SupportAccessPageProps) {
  const intl = useIntl();
  const [round, setRound] = useState(0);
  const [approving, setApproving] = useState<string>(); // the request whose confirmation is open
  const [taking, setTaking] = useState(false); // one step at a time
  const [said, setSaid] = useState<{ step: Step } | { code: string }>();
  const notice = useRef<HTMLParagraphElement>(null);
  const opener = useRef<HTMLElement>(null);
  const pages = usePages((cursor) => listAccesses(cursor), String(round));
  const members = useLoad(
    async () => (canReadMembers ? (await listMembers(MOST)).items : []),
    String(canReadMembers),
  );
  const people = new Map(
    (members.kind === "ready" ? members.value : []).map(({ user_id: id, email }) => [
      id,
      email ?? id,
    ]),
  );
  useLayoutEffect(() => {
    if (said !== undefined) notice.current?.focus(); // what had the focus is gone, or moved to another list
  }, [said]);

  const listed = pages.state === "loading" ? (pages.before ?? []) : pages.items;
  const waiting = listed.filter(({ state }) => state === "waiting");
  const open = listed.filter(({ state }) => state === "open");
  const past = listed.filter(({ state }) => state !== "waiting" && state !== "open");

  /** Takes the step, and reads the list again however it went: somebody else may have been faster. */
  const go = async (step: Step, access: SupportAccess) => {
    setTaking(true);
    setSaid(undefined);
    try {
      await take(step, access.id);
      setSaid({ step });
    } catch (error) {
      setSaid({ code: error instanceof ApiError ? error.code : "unexpected" });
    } finally {
      setTaking(false);
      setApproving(undefined);
      setRound((before) => before + 1);
    }
  };

  return (
    <div className="flex max-w-5xl flex-col gap-4">
      <h1 className="text-2xl font-semibold">
        {intl.formatMessage({ id: "admin.support.title" })}
      </h1>
      <p>{intl.formatMessage({ id: "admin.support.about" })}</p>
      <p
        ref={notice}
        role={said !== undefined && "code" in said ? "alert" : "status"}
        tabIndex={-1}
        className="font-medium focus:outline-none"
      >
        {said !== undefined &&
          intl.formatMessage({
            id: "code" in said ? supportError(said.code) : `admin.support.done.${said.step}`,
          })}
      </p>
      {pages.state === "loading" && listed.length === 0 && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {pages.state === "failed" && (
        <Failure
          code={pages.code ?? "unexpected"}
          message={supportReadError}
          onRetry={() => {
            setRound((before) => before + 1);
          }}
        />
      )}
      {pages.state === "ready" && listed.length === 0 && (
        <p>{intl.formatMessage({ id: "admin.support.none" })}</p>
      )}
      {waiting.map((access) => (
        <Card key={access.id} title={intl.formatMessage({ id: "admin.support.waiting" })}>
          <div className="flex flex-col gap-4">
            <Facts access={access} people={people} />
            {approving === access.id ? (
              <ActionForm
                label={intl.formatMessage({ id: "admin.support.confirm" })}
                action={intl.formatMessage(
                  { id: "admin.support.confirmAction" },
                  { hours: access.hours },
                )}
                message={supportError}
                onSubmit={() => go("approve", access)}
                onClose={() => {
                  setApproving(undefined);
                  requestAnimationFrame(() => opener.current?.focus()); // back with the next render
                }}
              >
                <Scope />
              </ActionForm>
            ) : (
              <div className="flex flex-wrap gap-3">
                <Button
                  ref={(button) => {
                    if (button !== null) opener.current = button;
                  }}
                  disabled={taking}
                  onClick={() => {
                    setSaid(undefined);
                    setApproving(access.id);
                  }}
                >
                  {intl.formatMessage({ id: "admin.support.approve" })}
                </Button>
                <Button
                  variant="secondary"
                  disabled={taking}
                  onClick={() => void go("decline", access)}
                >
                  {intl.formatMessage({ id: "admin.support.decline" })}
                </Button>
              </div>
            )}
          </div>
        </Card>
      ))}
      {open.map((access) => (
        <Card key={access.id} title={intl.formatMessage({ id: "admin.support.open" })}>
          <div className="flex flex-col items-start gap-4">
            <Facts access={access} people={people} />
            <Button variant="danger" disabled={taking} onClick={() => void go("end", access)}>
              {intl.formatMessage({ id: "admin.support.end" })}
            </Button>
          </div>
        </Card>
      ))}
      {past.length > 0 && (
        <Card title={intl.formatMessage({ id: "admin.support.past" })}>
          <ul className="flex flex-col divide-y divide-line-subtle">
            {past.map((access) => (
              <li key={access.id} className="py-4 first:pt-0">
                <Facts access={access} people={people} />
              </li>
            ))}
          </ul>
        </Card>
      )}
      {listed.length > 0 && <MoreButton pages={pages} message={supportReadError} />}
    </div>
  );
}

/** A list that could not be read says nothing of a step. */
const supportReadError = (code: string) =>
  code === "unreachable" ? "admin.error.unreachable" : "admin.error.generic";

/** What support sees, and what it cannot do. */
function Scope() {
  const intl = useIntl();
  return (
    <div className="flex flex-col gap-3 text-sm">
      {(["sees", "not"] as const).map((part) => (
        <div key={part}>
          <p className="font-medium">{intl.formatMessage({ id: `admin.support.${part}` })}</p>
          <ul className="list-disc pl-5">
            {part === "sees"
              ? LINES.map((one) => (
                  <li key={one}>{intl.formatMessage({ id: `admin.support.sees.${one}` })}</li>
                ))
              : NOT.map((one) => (
                  <li key={one}>{intl.formatMessage({ id: `admin.support.not.${one}` })}</li>
                ))}
          </ul>
        </div>
      ))}
      <p>{intl.formatMessage({ id: "admin.support.names" })}</p>
      <p>{intl.formatMessage({ id: "admin.support.kept" })}</p>
    </div>
  );
}

interface FactsProps {
  access: SupportAccess;
  /** The address of each member, by id. */
  people: ReadonlyMap<string, string>;
}

function Facts({ access, people }: FactsProps) {
  const intl = useIntl();
  const time = (value: string) =>
    intl.formatDate(value, { dateStyle: "short", timeStyle: "short" });
  const { state, answered_by: by } = access;
  const facts: [string, ReactNode][] = [
    [intl.formatMessage({ id: "admin.support.asked" }), time(access.requested_at)],
    [
      intl.formatMessage({ id: "admin.support.hours" }),
      intl.formatMessage({ id: "admin.support.hoursValue" }, { hours: access.hours }),
    ],
  ];
  if (state === "waiting")
    facts.push([intl.formatMessage({ id: "admin.support.answerBy" }), time(access.answer_by)]);
  if (access.answered_at !== null)
    facts.push([
      intl.formatMessage({
        id: state === "declined" ? "admin.support.declinedBy" : "admin.support.approvedBy",
      }),
      `${by === null ? "" : (people.get(by) ?? by)}, ${time(access.answered_at)}`,
    ]);
  const covers = COVERS[access.list_version ?? 0];
  if (covers !== undefined)
    facts.push([
      intl.formatMessage({ id: "admin.support.covers" }),
      intl.formatMessage({ id: covers }),
    ]);
  if (state === "open" && access.ends_at !== null)
    facts.push([intl.formatMessage({ id: "admin.support.endsAt" }), time(access.ends_at)]);
  if (access.ended_at !== null && access.ended_by !== null)
    facts.push([
      intl.formatMessage({ id: "admin.support.endedAt" }),
      `${time(access.ended_at)}, ${intl.formatMessage({ id: `admin.support.endedBy.${access.ended_by}` })}`,
    ]);
  if (access.ends_at !== null)
    facts.push([
      intl.formatMessage({ id: "admin.support.reads" }),
      <Link
        key="reads"
        to="/admin/audit"
        search={{ target: access.id }}
        className="text-accent underline"
      >
        {intl.formatMessage({ id: "admin.support.readsValue" }, { reads: access.reads })}
      </Link>,
    ]);
  facts.push([
    intl.formatMessage({ id: "admin.support.person" }),
    <span key="person" className="wrap-anywhere">
      {access.requested_by}
    </span>,
  ]);
  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-wrap items-start gap-3">
        <Badge tone={TONES[state]}>
          {intl.formatMessage({ id: `admin.support.state.${state}` })}
        </Badge>
        <p className="font-medium wrap-anywhere whitespace-pre-line">{access.reason}</p>
      </div>
      <dl className="grid gap-3 text-sm sm:grid-cols-2">
        {facts.map(([name, value]) => (
          <div key={name}>
            <dt className="text-fg-muted">{name}</dt>
            <dd>{value}</dd>
          </div>
        ))}
      </dl>
    </div>
  );
}
