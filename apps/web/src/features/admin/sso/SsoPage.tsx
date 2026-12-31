import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";

import { useCan } from "../../../auth/AuthProvider";
import { Card } from "../../../design-system";
import { ApiError } from "../../../lib/apiError";
import { Failure } from "../../../lib/Failure";
import { READ_MS, READS } from "../outcome";
import { pause } from "../pause";
import { readSso, type Read, type Sso } from "./api";
import { ConnectionCard } from "./ConnectionCard";
import { DomainsCard } from "./DomainsCard";
import { ProvisioningCard } from "./ProvisioningCard";
import { errorMessage } from "./words";

/**
 * Asks the API for a change. Answers why it was refused, or undefined once it is accepted; how it ended is then shown
 * on the page. `failureOf` finds why it failed in what was read after it.
 */
export type Ask = (
  request: () => Promise<void>,
  failureOf: (sso: Sso) => string | null | undefined,
) => Promise<string | undefined>;

type Notice = { kind: "working" | "done" | "slow" } | { kind: "failed"; code: string };

/** Whether the identity worker is still making something that was asked for. */
function underWay({ domains, connection }: Sso): boolean {
  return (
    connection?.status === "running" ||
    domains.some(
      ({ state, error_code: code }) =>
        state === "checking" || (state === "removing" && code === null),
    )
  );
}

/** Read again after a wait: it may have changed. */
const isGone = (signal: AbortSignal) => signal.aborted;

/** How people of the organization sign in through its own identity provider: domains, what to register, the connection. */
export function SsoPage() {
  const intl = useIntl();
  const can = useCan();
  const [read, setRead] = useState<Read>();
  const [failure, setFailure] = useState<string>();
  const [notice, setNotice] = useState<Notice>();
  const [sending, setSending] = useState(false);
  const [attempt, setAttempt] = useState(0); // each reads the settings again
  const load = () => {
    setAttempt((before) => before + 1);
  };
  const said = useRef<HTMLDivElement>(null);
  /** Aborted once the page is left. Reading again does not end it: a change that is followed goes on. */
  const left = useRef(new AbortController());

  /** Reads the settings until nothing is under way, for about a minute. The last ones read, or undefined. */
  const follow = useCallback(async (signal: AbortSignal): Promise<Sso | undefined> => {
    for (let count = 0; count < READS; count += 1) {
      await pause(READ_MS, signal);
      if (signal.aborted) return undefined;
      const now = await readSso().catch((error: unknown) => {
        if (error instanceof ApiError && ["forbidden", "unauthenticated"].includes(error.code))
          throw error;
        return undefined; // any other failure may pass
      });
      if (isGone(signal)) return undefined;
      if (now === undefined) continue;
      setRead(now);
      if (!underWay(now.sso)) return now.sso;
    }
    return undefined;
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    left.current = controller;
    return () => {
      controller.abort();
    };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    readSso()
      .then(async (now) => {
        if (signal.aborted) return;
        setFailure(undefined);
        setRead(now);
        if (underWay(now.sso)) await follow(signal); // asked for before the page was opened
      })
      .catch((error: unknown) => {
        if (!signal.aborted) setFailure(error instanceof ApiError ? error.code : "unexpected");
      });
    return () => {
      controller.abort();
    };
  }, [follow, attempt]);

  const working = notice?.kind === "working";
  useLayoutEffect(() => {
    if (working) said.current?.focus(); // the form that had the focus is gone
  }, [working]);

  const ask: Ask = async (request, failureOf) => {
    const { signal } = left.current;
    setSending(true);
    setNotice(undefined);
    try {
      await request();
    } catch (error) {
      const code = error instanceof ApiError ? error.code : "unexpected";
      // Somebody else was first, or the answer was lost: show what there is now.
      if (code === "precondition_failed" || code === "unreachable") load();
      return code;
    } finally {
      setSending(false);
    }
    if (signal.aborted) return undefined;
    setNotice({ kind: "working" });
    void follow(signal)
      .then(
        (now): Notice => {
          if (now === undefined) return { kind: "slow" };
          const code = failureOf(now);
          return code ? { kind: "failed", code } : { kind: "done" };
        },
        (error: unknown): Notice => ({
          kind: "failed",
          code: error instanceof ApiError ? error.code : "unexpected",
        }),
      )
      .then((ended) => {
        if (!signal.aborted) setNotice(ended);
      });
    return undefined;
  };

  const busy = working || sending;
  return (
    <div className="flex max-w-5xl flex-col gap-4">
      <h1 className="text-2xl font-semibold">{intl.formatMessage({ id: "admin.sso.title" })}</h1>
      <p>{intl.formatMessage({ id: "admin.sso.about" })}</p>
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
      {failure !== undefined && <Failure code={failure} message={errorMessage} onRetry={load} />}
      {read === undefined && failure === undefined && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {read !== undefined && (
        <>
          <DomainsCard domains={read.sso.domains} busy={busy} onAsk={ask} onAdded={load} />
          <RegisterCard sso={read.sso} />
          <ConnectionCard read={read} busy={busy} onAsk={ask} />
          {can("api_keys.manage") && can("users.manage") && (
            <ProvisioningCard
              domainProven={read.sso.domains.some(({ state }) => state === "proven")}
            />
          )}
        </>
      )}
    </div>
  );
}

/** What the organization's provider is told of Horizon, and where its people sign in. */
function RegisterCard({ sso }: { sso: Sso }) {
  const intl = useIntl();
  const rows = [
    ["admin.sso.register.signIn", `${window.location.origin}${sso.sign_in_path}`],
    ["admin.sso.register.redirect", sso.redirect_uri],
    ["admin.sso.register.entity", sso.entity_id],
  ] as const;
  return (
    <Card title={intl.formatMessage({ id: "admin.sso.register.title" })}>
      <p className="mb-3">{intl.formatMessage({ id: "admin.sso.register.about" })}</p>
      <dl className="flex flex-col gap-3">
        {rows.map(([id, value]) => (
          <div key={id}>
            <dt className="font-medium">{intl.formatMessage({ id })}</dt>
            <dd className="wrap-anywhere">
              {value === null ? (
                intl.formatMessage({ id: "admin.sso.register.none" })
              ) : (
                <code>{value}</code>
              )}
            </dd>
          </div>
        ))}
      </dl>
    </Card>
  );
}
