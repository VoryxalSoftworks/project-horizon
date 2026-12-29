/** One request for a tenant: how it goes, read again until it ends, and what to do once it did. */
import { Link, useNavigate } from "@tanstack/react-router";
import { useEffect, useState } from "react";
import { useIntl } from "react-intl";
import { Button, Card } from "@horizon/web-kit/design-system";
import { ApiError, Failure, useFormat } from "@horizon/web-kit/lib";

import { useConsole } from "../../auth/SignIn";
import { readError } from "../tenants/words";
import { readRequest, requestTenant, type TenantRequest } from "./api";
import { askError, codeOf, reasonText, RequestState } from "./words";

const EVERY = 3_000; // ms between two looks at a request that goes on
/** Asking again changes nothing: it takes another slug, or another name. */
const NEEDS_ANOTHER = ["slug_taken", "invalid_request"];

export function TenantRequestPage({ id }: { id: string }) {
  const intl = useIntl();
  const { api } = useConsole();
  const { date } = useFormat();
  const [read, setRead] = useState<TenantRequest>();
  const [failed, setFailed] = useState<string>();
  const [round, setRound] = useState(0);
  const isOver = read !== undefined && read.ended_at !== null;

  useEffect(() => {
    if (isOver) return undefined;
    let isCurrent = true;
    let timer: number | undefined;
    const look = () => {
      readRequest(api, id)
        .then(
          (request) => {
            if (!isCurrent) return;
            setRead(request);
            setFailed(undefined);
          },
          (error: unknown) => {
            if (isCurrent) setFailed(error instanceof ApiError ? error.code : "unexpected");
          },
        )
        .finally(() => {
          if (isCurrent) timer = window.setTimeout(look, EVERY);
        });
    };
    look();
    return () => {
      isCurrent = false;
      window.clearTimeout(timer);
    };
  }, [api, id, isOver, round]);

  if (read === undefined)
    return failed === undefined ? (
      <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
    ) : (
      <Failure
        code={failed}
        message={readError}
        onRetry={() => {
          setFailed(undefined);
          setRound((before) => before + 1);
        }}
      />
    );

  const request = read;
  return (
    <div className="flex max-w-3xl flex-col gap-4">
      <header className="flex flex-col gap-1">
        <div className="flex flex-wrap items-center gap-3">
          <h1 className="text-2xl font-semibold wrap-anywhere">{request.name}</h1>
          <RequestState state={request.state} />
        </div>
        <p className="text-sm text-fg-muted wrap-anywhere">
          {request.slug} ·{" "}
          {intl.formatMessage(
            { id: "tenantRequests.askedBy" },
            { who: request.requested_by, when: date(new Date(request.requested_at)) },
          )}
        </p>
      </header>
      <Card>
        <div className="flex flex-col items-start gap-4">
          <Progress request={request} />
          {request.state === "done" && request.tenant_id !== null && (
            <Button asChild>
              <Link to="/tenants/$tenantId" params={{ tenantId: request.tenant_id }}>
                {intl.formatMessage({ id: "tenantRequests.openTenant" })}
              </Link>
            </Button>
          )}
          {request.state === "failed" && <Again request={request} />}
          {failed !== undefined && !isOver && (
            <p className="text-sm text-fg-muted">
              {intl.formatMessage({ id: "tenantRequests.stale" })}
            </p>
          )}
        </div>
      </Card>
      <Link
        to="/tenant-requests"
        activeOptions={{ exact: true }}
        className="self-start text-accent underline"
      >
        {intl.formatMessage({ id: "tenantRequests.title" })}
      </Link>
    </div>
  );
}

/** Where the request is, in words. A screen reader hears each change. */
function Progress({ request }: { request: TenantRequest }) {
  const intl = useIntl();
  const { state, reason, attempts, late } = request;
  const next = new Date(request.next_attempt_at);
  return (
    <div role="status" className="flex flex-col gap-2">
      <p className="font-medium">{intl.formatMessage({ id: `tenantRequests.now.${state}` })}</p>
      {reason !== null && <p>{intl.formatMessage({ id: reasonText(reason) })}</p>}
      {state === "waiting" && reason !== null && !late && (
        <p>
          {intl.formatMessage(
            { id: "tenantRequests.next" },
            { time: intl.formatTime(next, { hour: "2-digit", minute: "2-digit" }) },
          )}
        </p>
      )}
      {state === "failed" && attempts > 1 && (
        <p>{intl.formatMessage({ id: "tenantRequests.attempts" }, { attempts })}</p>
      )}
      {state === "failed" && request.tenant_id !== null && request.repeated_by === null && (
        <p>{intl.formatMessage({ id: "tenantRequests.unfinished" })}</p>
      )}
      {late && (
        <p className="font-medium text-warning">
          {intl.formatMessage({ id: "tenantRequests.slow" })}
        </p>
      )}
    </div>
  );
}

/** What to do after a request that failed: open the one that repeated it, ask for the same tenant again, or for one with
 * another short name. */
function Again({ request }: { request: TenantRequest }) {
  const intl = useIntl();
  const { api } = useConsole();
  const navigate = useNavigate();
  const [isAsking, setAsking] = useState(false);
  const [refused, setRefused] = useState<string>();
  if (request.repeated_by !== null)
    return (
      <>
        <p>{intl.formatMessage({ id: "tenantRequests.repeated" })}</p>
        <Button asChild>
          <Link to="/tenant-requests/$requestId" params={{ requestId: request.repeated_by }}>
            {intl.formatMessage({ id: "tenantRequests.openLast" })}
          </Link>
        </Button>
      </>
    );
  if (request.reason !== null && NEEDS_ANOTHER.includes(request.reason))
    return (
      <Button asChild>
        <Link to="/tenant-requests/new">
          {intl.formatMessage({ id: "tenantRequests.another" })}
        </Link>
      </Button>
    );

  const ask = async () => {
    if (isAsking) return;
    setAsking(true);
    setRefused(undefined);
    try {
      const { id } = await requestTenant(api, { slug: request.slug, name: request.name });
      await navigate({ to: "/tenant-requests/$requestId", params: { requestId: id } });
    } catch (error) {
      setRefused(codeOf(error instanceof ApiError ? error : new ApiError("unexpected")));
      setAsking(false);
    }
  };
  return (
    <>
      {refused !== undefined && (
        <p role="alert" className="font-medium text-danger">
          {intl.formatMessage({ id: askError(refused) })}
        </p>
      )}
      <Button aria-disabled={isAsking} onClick={() => void ask()}>
        {intl.formatMessage({ id: "common.retry" })}
      </Button>
    </>
  );
}
