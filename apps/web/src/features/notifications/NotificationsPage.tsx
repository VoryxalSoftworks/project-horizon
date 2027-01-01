import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { useIntl } from "react-intl";

import { Badge, Card, cx } from "../../design-system";
import { Failure } from "../../lib/Failure";
import { useFormat } from "../../lib/format";
import { MoreButton } from "../../lib/MoreButton";
import { usePages } from "../../lib/usePages";
import { listNotifications, markRead, type Notification } from "./api";
import { errorMessage, kindName } from "./messages";

const isSupport = (kind: Notification["kind"]) =>
  kind === "support_requested" || kind === "support_opened";
/** Whether it is of the whole company, so that its scope says nothing. */
const hasNoScope = (kind: Notification["kind"]) => isSupport(kind) || kind === "urgent_purchases";

/** Whether its scope is a day: the last one of what ends. */
const isEnding = (kind: Notification["kind"]) =>
  kind === "sso_ending" || kind === "scim_key_ending";

/** What a notification opens: its forecast run, the forecasts when a scheduled one did not start, its plan or the
 * comment on it, the plans when the cycle whose deadline it is has none yet, the settings of the company's sign-in
 * and its directory, the accesses of the Horizon team, or the purchase suggestions. */
const targetOf = ({
  kind,
  run_id: runId,
  plan_version_id: planId,
  comment_id: comment,
}: Notification) =>
  isSupport(kind)
    ? ({ to: "/admin/support-access" } as const)
    : isEnding(kind)
      ? ({ to: "/admin/sso" } as const)
      : kind === "urgent_purchases"
        ? ({ to: "/purchases" } as const)
        : kind === "schedule_missed"
          ? ({ to: "/forecast-runs" } as const)
          : runId !== null
            ? ({ to: "/forecast-runs/$runId", params: { runId } } as const)
            : planId === null
              ? ({ to: "/plans" } as const)
              : ({
                  to: "/plans/$planId",
                  params: { planId },
                  search: { comment: comment ?? undefined },
                } as const);

export interface NotificationsPageProps {
  /** A notification was marked read: the unread count changed. */
  onRead: () => void;
}

/** The user's notifications, the newest first. Each opens what it is about, which marks it read. */
export function NotificationsPage({ onRead }: NotificationsPageProps) {
  const intl = useIntl();
  const { day } = useFormat();
  const [attempt, setAttempt] = useState(0);
  const [read, setRead] = useState<ReadonlySet<string>>(new Set()); // since the list was loaded
  const pages = usePages((cursor) => listNotifications(cursor), String(attempt));
  const isRead = (one: Notification) => one.read_at !== null || read.has(one.id);

  /** The page opens whether or not this works: one that could not be marked stays unread. */
  const opened = (one: Notification) => {
    if (isRead(one)) return;
    markRead(one.id).then(
      () => {
        setRead((before) => new Set([...before, one.id]));
        onRead();
      },
      () => undefined,
    );
  };

  return (
    <div className="flex max-w-5xl flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-semibold">
          {intl.formatMessage({ id: "notifications.title" })}
        </h1>
        <Link to="/notifications/preferences" className="text-accent underline">
          {intl.formatMessage({ id: "notifications.preferences.title" })}
        </Link>
      </div>
      <p>{intl.formatMessage({ id: "notifications.about" })}</p>
      {pages.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {pages.state === "failed" && (
        <Failure
          code={pages.code ?? "unexpected"}
          message={errorMessage}
          onRetry={() => {
            setAttempt((before) => before + 1);
          }}
        />
      )}
      {pages.state === "ready" && pages.items.length === 0 && (
        <p>{intl.formatMessage({ id: "notifications.empty" })}</p>
      )}
      {pages.items.length > 0 && (
        <Card>
          <table className="w-full text-sm">
            <thead className="text-left text-fg-muted">
              <tr>
                <th scope="col">{intl.formatMessage({ id: "notifications.what" })}</th>
                <th scope="col">{intl.formatMessage({ id: "notifications.when" })}</th>
                <th scope="col">{intl.formatMessage({ id: "notifications.state" })}</th>
              </tr>
            </thead>
            <tbody>
              {pages.items.map((one) => (
                <tr key={one.id} className="border-t border-line-subtle">
                  <th
                    scope="row"
                    className={cx("py-2 text-left", isRead(one) ? "font-normal" : "font-semibold")}
                  >
                    <Link
                      {...targetOf(one)}
                      className="text-accent underline"
                      onClick={() => {
                        opened(one);
                      }}
                      onAuxClick={(event) => {
                        if (event.button === 1) opened(one); // the middle button: in a new tab
                      }}
                    >
                      {kindName(intl, one.kind)}
                      {!hasNoScope(one.kind) &&
                        `: ${isEnding(one.kind) ? day(one.scope) : one.scope}`}
                    </Link>
                  </th>
                  <td>
                    {intl.formatDate(one.created_at, { dateStyle: "short", timeStyle: "short" })}
                  </td>
                  <td>
                    <Badge tone={isRead(one) ? "neutral" : "accent"}>
                      {intl.formatMessage({
                        id: isRead(one) ? "notifications.read" : "notifications.unread",
                      })}
                    </Badge>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          <MoreButton pages={pages} message={errorMessage} />
        </Card>
      )}
    </div>
  );
}
