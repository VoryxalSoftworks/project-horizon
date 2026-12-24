import { Fragment, useEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";

import { useAccount } from "../../auth/AuthProvider";
import { Badge, Button, Card } from "../../design-system";
import { ApiError } from "../../lib/apiError";
import { Failure } from "../../lib/Failure";
import { useFormat } from "../../lib/format";
import { MoreButton } from "../../lib/MoreButton";
import { usePages } from "../../lib/usePages";
import { listMembers, type Member } from "./api";
import { InviteForm, RemoveForm, RolesForm, type Ask } from "./forms";
import { errorMessage, roleName, stateName, stateOf, stateTone } from "./messages";
import { outcomeOf } from "./outcome";

type Open = { form: "invite"; member?: Member } | { form: "roles" | "remove"; member: Member };

/** How the last change asked for is going. The identity worker makes it, in the background. */
type Notice = { kind: "working" | "done" | "slow" } | { kind: "failed"; code: string };

/** The members of the organization and the people invited, and the changes to them, one at a time. */
export function MembersPage() {
  const intl = useIntl();
  const [open, setOpen] = useState<Open>();
  const [notice, setNotice] = useState<Notice>();
  const [round, setRound] = useState(0);
  const said = useRef<HTMLDivElement>(null);
  const left = useRef(new AbortController());
  useEffect(() => {
    const controller = new AbortController();
    left.current = controller;
    return () => {
      controller.abort();
    };
  }, []);
  const members = usePages((cursor) => listMembers(cursor), String(round));
  const working = notice?.kind === "working";
  useEffect(() => {
    if (working) said.current?.focus(); // the form that had the focus is gone
  }, [working]);
  const reload = () => {
    setRound((before) => before + 1);
  };
  const close = () => {
    setOpen(undefined);
  };
  const show = (next: Open) => {
    setNotice(undefined);
    setOpen(next);
  };

  const ask: Ask = async (request) => {
    const { signal } = left.current;
    let changeId: string;
    try {
      changeId = (await request()).id;
    } catch (error) {
      return error instanceof ApiError ? error.code : "unexpected";
    }
    if (signal.aborted) return undefined;
    close();
    setNotice({ kind: "working" });
    void outcomeOf(changeId, signal)
      .then(
        (change): Notice =>
          change === undefined
            ? { kind: "slow" }
            : change.status === "done"
              ? { kind: "done" }
              : { kind: "failed", code: change.error_code ?? "unexpected" },
        (error: unknown): Notice => ({
          kind: "failed",
          code: error instanceof ApiError ? error.code : "unexpected",
        }),
      )
      .then((ended) => {
        if (signal.aborted) return;
        setNotice(ended);
        reload();
      });
    return undefined;
  };

  return (
    <div className="flex max-w-5xl flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-semibold">
          {intl.formatMessage({ id: "admin.members.title" })}
        </h1>
        {open?.form !== "invite" && (
          <Button
            disabled={working}
            onClick={() => {
              show({ form: "invite" });
            }}
          >
            {intl.formatMessage({ id: "admin.members.invite" })}
          </Button>
        )}
      </div>
      <div ref={said} tabIndex={-1} className="focus:outline-none">
        {notice?.kind === "failed" ? (
          <p role="alert" className="font-medium text-danger">
            {intl.formatMessage({ id: errorMessage(notice.code) })}
          </p>
        ) : (
          <p role="status">
            {notice !== undefined && intl.formatMessage({ id: `admin.change.${notice.kind}` })}
          </p>
        )}
      </div>
      {open?.form === "invite" && (
        <Card title={intl.formatMessage({ id: "admin.members.invite" })}>
          <InviteForm
            key={open.member?.id ?? "new"}
            member={open.member}
            onAsk={ask}
            onClose={close}
          />
        </Card>
      )}
      {members.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {members.state === "failed" && (
        <Failure code={members.code ?? "unexpected"} message={errorMessage} onRetry={reload} />
      )}
      {members.items.length > 0 && (
        <Card>
          <Table
            members={members.items}
            open={open}
            busy={working}
            onOpen={show}
            onAsk={ask}
            onClose={close}
          />
          <MoreButton pages={members} message={errorMessage} />
        </Card>
      )}
    </div>
  );
}

interface TableProps {
  members: Member[];
  open: Open | undefined;
  busy: boolean;
  onOpen: (open: Open) => void;
  onAsk: Ask;
  onClose: () => void;
}

const COLUMNS = ["person", "roles", "state", "actions"] as const;

function Table({ members, open, busy, onOpen, onAsk, onClose }: TableProps) {
  const intl = useIntl();
  const { date } = useFormat();
  const { me } = useAccount();
  const [now] = useState(() => Date.now());
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead className="text-left text-fg-muted">
          <tr>
            {COLUMNS.map((name) => (
              <th key={name} scope="col" className="pr-3">
                {intl.formatMessage({ id: `admin.members.${name}` })}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {members.map((member) => {
            const state = stateOf(member, now);
            const name = member.email ?? member.user_id;
            const own = member.user_id === me.user_id;
            const editing =
              open !== undefined && open.member?.id === member.id ? open.form : undefined;
            const action = (id: ActionId, next: Open) => (
              <Button
                size="sm"
                variant="secondary"
                disabled={busy}
                aria-label={intl.formatMessage(
                  { id: "admin.members.actionOn" },
                  { action: intl.formatMessage({ id: `admin.members.${id}` }), member: name },
                )}
                onClick={() => {
                  onOpen(next);
                }}
              >
                {intl.formatMessage({ id: `admin.members.${id}` })}
              </Button>
            );
            return (
              <Fragment key={member.id}>
                <tr className="border-t border-line-subtle align-top">
                  <th scope="row" className="py-2 pr-3 text-left font-normal wrap-anywhere">
                    {name} {own && intl.formatMessage({ id: "admin.members.you" })}
                  </th>
                  <td className="py-2 pr-3">
                    {intl.formatList(member.roles.map((role) => roleName(intl, role)))}
                  </td>
                  <td className="py-2 pr-3">
                    <Badge tone={stateTone(state)}>{stateName(intl, state)}</Badge>
                    {state === "invited" && member.expires_at !== null && (
                      <p className="mt-1 text-fg-muted">
                        {intl.formatMessage(
                          { id: "admin.members.until" },
                          { day: date(new Date(member.expires_at)) },
                        )}
                      </p>
                    )}
                  </td>
                  <td className="py-2">
                    {!own && (
                      <div className="flex flex-wrap gap-2">
                        {member.state === "invited" &&
                          action("inviteAgain", { form: "invite", member })}
                        {action("changeRoles", { form: "roles", member })}
                        {action(member.state === "invited" ? "cancelInvitation" : "remove", {
                          form: "remove",
                          member,
                        })}
                      </div>
                    )}
                  </td>
                </tr>
                {(editing === "roles" || editing === "remove") && (
                  <tr>
                    <td colSpan={COLUMNS.length} className="py-3">
                      {editing === "roles" ? (
                        <RolesForm member={member} onAsk={onAsk} onClose={onClose} />
                      ) : (
                        <RemoveForm member={member} onAsk={onAsk} onClose={onClose} />
                      )}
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

type ActionId = "inviteAgain" | "changeRoles" | "cancelInvitation" | "remove";
