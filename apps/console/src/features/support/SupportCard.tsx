import { Link } from "@tanstack/react-router";
import { useLayoutEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";
import {
  Badge,
  type BadgeTone,
  Button,
  Card,
  SelectField,
  TextField,
} from "@horizon/web-kit/design-system";
import { ActionForm, ApiError, Failure, MoreButton, usePages } from "@horizon/web-kit/lib";

import { useConsole } from "../../auth/SignIn";
import {
  askAccess,
  endAccess,
  HOURS,
  listAccesses,
  MAX_REASON,
  MIN_REASON,
  supportError,
  type SupportAccess,
} from "./api";

const TONES: Record<SupportAccess["state"], BadgeTone> = {
  waiting: "warning",
  open: "accent",
  declined: "neutral",
  withdrawn: "neutral",
  unanswered: "neutral",
  ended: "neutral",
};

export function AccessState({ state }: { state: SupportAccess["state"] }) {
  const intl = useIntl();
  return <Badge tone={TONES[state]}>{intl.formatMessage({ id: `support.state.${state}` })}</Badge>;
}

export interface SupportCardProps {
  tenantId: string;
  /** Only an active tenant can be asked. */
  isActive: boolean;
}

/** The accesses to a tenant's data: asks its admins for one, goes to an open one, and lists the past ones. */
export function SupportCard({ tenantId, isActive }: SupportCardProps) {
  const intl = useIntl();
  const { api } = useConsole();
  const [round, setRound] = useState(0);
  const [isAsking, setAsking] = useState(false);
  const [ending, setEnding] = useState(false);
  const [said, setSaid] = useState<{ done: "asked" | "ended" } | { code: string }>();
  const opener = useRef<HTMLButtonElement>(null);
  const notice = useRef<HTMLParagraphElement>(null);
  const pages = usePages(
    (cursor) => listAccesses(api, tenantId, cursor),
    `${tenantId} ${String(round)}`,
  );
  const listed = pages.state === "loading" ? (pages.before ?? []) : pages.items;
  const mine = listed.some(
    ({ mine: own, state }) => own && (state === "waiting" || state === "open"),
  );
  useLayoutEffect(() => {
    if (said !== undefined) notice.current?.focus();
  }, [said]);

  const reload = () => {
    setRound((before) => before + 1);
  };
  const end = async (access: SupportAccess) => {
    setEnding(true);
    setSaid(undefined);
    try {
      await endAccess(api, { tenantId, accessId: access.id });
      setSaid({ done: "ended" });
    } catch (error) {
      setSaid({ code: error instanceof ApiError ? error.code : "unexpected" });
    } finally {
      setEnding(false);
      reload();
    }
  };

  return (
    <Card title={intl.formatMessage({ id: "support.title" })}>
      <div className="flex flex-col items-start gap-4">
        <p className="text-sm">{intl.formatMessage({ id: "support.about" })}</p>
        <p
          ref={notice}
          role={said !== undefined && "code" in said ? "alert" : "status"}
          tabIndex={-1}
          className="font-medium focus:outline-none"
        >
          {said !== undefined &&
            intl.formatMessage({
              id: "code" in said ? supportError(said.code) : `support.done.${said.done}`,
            })}
        </p>
        {!isActive && <p>{intl.formatMessage({ id: "support.error.tenant_not_active" })}</p>}
        {isActive && !isAsking && !mine && pages.state === "ready" && (
          <Button
            ref={opener}
            onClick={() => {
              setSaid(undefined);
              setAsking(true);
            }}
          >
            {intl.formatMessage({ id: "support.ask" })}
          </Button>
        )}
        {isAsking && (
          <AskAccess
            tenantId={tenantId}
            onAsked={() => {
              setAsking(false);
              setSaid({ done: "asked" });
              reload();
            }}
            onLost={reload}
            onClose={() => {
              setAsking(false);
              requestAnimationFrame(() => opener.current?.focus()); // back with the next render
            }}
          />
        )}
        {pages.state === "loading" && listed.length === 0 && (
          <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
        )}
        {pages.state === "failed" && (
          <Failure code={pages.code ?? "unexpected"} message={supportError} onRetry={reload} />
        )}
        {pages.state === "ready" && listed.length === 0 && (
          <p>{intl.formatMessage({ id: "support.none" })}</p>
        )}
        {listed.length > 0 && (
          <ul className="flex w-full flex-col divide-y divide-line-subtle">
            {listed.map((access) => (
              <AccessRow
                key={access.id}
                tenantId={tenantId}
                access={access}
                busy={ending}
                onEnd={() => void end(access)}
              />
            ))}
          </ul>
        )}
        <MoreButton pages={pages} message={supportError} />
      </div>
    </Card>
  );
}

interface AccessRowProps {
  tenantId: string;
  access: SupportAccess;
  busy: boolean;
  onEnd: () => void;
}

function AccessRow({ tenantId, access, busy, onEnd }: AccessRowProps) {
  const intl = useIntl();
  const time = (value: string) =>
    intl.formatDate(value, { dateStyle: "short", timeStyle: "short" });
  const { state, mine } = access;
  return (
    <li className="flex flex-col items-start gap-2 py-4 first:pt-0">
      <div className="flex flex-wrap items-start gap-3">
        <AccessState state={state} />
        <p className="font-medium wrap-anywhere">{access.reason}</p>
      </div>
      <p className="text-sm text-fg-muted wrap-anywhere">
        {intl.formatMessage(
          { id: mine ? "support.askedByYou" : "support.askedBy" },
          { when: time(access.requested_at), hours: access.hours, who: access.requested_by },
        )}
        {state === "waiting" &&
          ` ${intl.formatMessage({ id: "support.answerBy" }, { when: time(access.answer_by) })}`}
        {state === "open" &&
          access.ends_at !== null &&
          ` ${intl.formatMessage({ id: "support.endsAt" }, { when: time(access.ends_at) })}`}
        {access.ended_at !== null &&
          access.ended_by !== null &&
          ` ${intl.formatMessage({ id: `support.endedBy.${access.ended_by}` }, { when: time(access.ended_at) })}`}
        {access.ends_at !== null &&
          ` ${intl.formatMessage({ id: "support.reads" }, { reads: access.reads })}`}
      </p>
      {mine && (state === "waiting" || state === "open") && (
        <div className="flex flex-wrap items-center gap-3">
          {state === "open" && (
            <Link
              to="/tenants/$tenantId/support/$accessId"
              params={{ tenantId, accessId: access.id }}
              className="text-accent underline"
            >
              {intl.formatMessage({ id: "support.look" })}
            </Link>
          )}
          <Button size="sm" variant="secondary" disabled={busy} onClick={onEnd}>
            {intl.formatMessage({ id: state === "open" ? "support.end" : "support.withdraw" })}
          </Button>
        </div>
      )}
    </li>
  );
}

interface AskAccessProps {
  tenantId: string;
  onAsked: () => void;
  /** No answer came, so the request may be there: the list says. */
  onLost: () => void;
  onClose: () => void;
}

function AskAccess({ tenantId, onAsked, onLost, onClose }: AskAccessProps) {
  const intl = useIntl();
  const { api } = useConsole();
  const [reason, setReason] = useState("");
  const [hours, setHours] = useState("1");
  const [isShort, setShort] = useState(false);
  const [code, setCode] = useState<string>();

  async function submit() {
    const text = reason.trim();
    setShort(text.length < MIN_REASON);
    setCode(undefined);
    if (text.length < MIN_REASON) return;
    try {
      await askAccess(api, tenantId, text, Number(hours));
    } catch (error) {
      setCode(error instanceof ApiError ? error.code : "unexpected");
      onLost();
      return;
    }
    onAsked();
  }

  return (
    <ActionForm
      label={intl.formatMessage({ id: "support.ask" })}
      action={intl.formatMessage({ id: "support.send" })}
      code={code}
      message={supportError}
      onSubmit={submit}
      onClose={onClose}
    >
      <TextField
        label={intl.formatMessage({ id: "support.reason" })}
        hint={intl.formatMessage({ id: "support.reasonHint" })}
        autoComplete="off"
        maxLength={MAX_REASON}
        value={reason}
        error={
          isShort
            ? intl.formatMessage({ id: "support.reasonShort" }, { least: MIN_REASON })
            : undefined
        }
        onChange={(event) => {
          setReason(event.target.value);
        }}
      />
      <SelectField
        label={intl.formatMessage({ id: "support.hours" })}
        value={hours}
        onChange={setHours}
      >
        {HOURS.map((one) => (
          <option key={one} value={one}>
            {intl.formatMessage({ id: "support.hoursValue" }, { hours: one })}
          </option>
        ))}
      </SelectField>
    </ActionForm>
  );
}
