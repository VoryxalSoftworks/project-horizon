import { type ReactNode, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";
import { Button, Card } from "@horizon/web-kit/design-system";
import { ApiError, Failure, useFormat } from "@horizon/web-kit/lib";

import type { Made } from "../../api/confirmed";
import { useConsole } from "../../auth/SignIn";
import { FlagsCard } from "../flags/FlagsCard";
import { SupportCard } from "../support/SupportCard";
import { readTenant, type Meter, type TenantDetail, type TenantRead } from "./api";
import { ChangePlan } from "./ChangePlan";
import { planOf } from "./plan";
import { LimitState, LimitText, planName, readError, TenantStatus } from "./words";

type State =
  { kind: "loading" } | { kind: "failed"; code: string } | { kind: "ready"; read: TenantRead };

/** One tenant: who it is, its plan and limits, how much it used this month, its feature flags, and what changes them. */
export function TenantPage({ id }: { id: string }) {
  const intl = useIntl();
  const { api } = useConsole();
  const [state, setState] = useState<State>({ kind: "loading" });
  const [round, setRound] = useState(0);
  const [isChanging, setChanging] = useState(false);
  const [made, setMade] = useState<Made>();
  const opener = useRef<HTMLButtonElement>(null);
  const notice = useRef<HTMLParagraphElement>(null);

  useEffect(() => {
    let isCurrent = true;
    readTenant(api, id).then(
      (read) => {
        if (isCurrent) setState({ kind: "ready", read });
      },
      (error: unknown) => {
        const code = error instanceof ApiError ? error.code : "unexpected";
        if (isCurrent) setState({ kind: "failed", code });
      },
    );
    return () => {
      isCurrent = false;
    };
  }, [api, id, round]);

  useLayoutEffect(() => {
    if (made !== undefined) notice.current?.focus(); // the form that had the focus is gone
  }, [made, state.kind]);

  const readAgain = () => {
    setState({ kind: "loading" });
    setRound((before) => before + 1);
  };
  const show = useCallback((read: TenantRead) => {
    setState({ kind: "ready", read });
  }, []);

  // Said also when the tenant can't be read again after a change: the change is made all the same.
  const said = made !== undefined && (
    <p ref={notice} role="status" tabIndex={-1} className="font-medium focus:outline-none">
      {intl.formatMessage({ id: made === "here" ? "change.done" : "change.error.already" })}
    </p>
  );
  if (state.kind !== "ready")
    return (
      <div className="flex flex-col gap-4">
        {said}
        {state.kind === "loading" ? (
          <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
        ) : (
          <Failure code={state.code} message={readError} onRetry={readAgain} />
        )}
      </div>
    );

  const { tenant } = state.read;
  const isErased = tenant.status === "erasing" || tenant.status === "erased";
  return (
    <div className="flex max-w-5xl flex-col gap-4">
      <header className="flex flex-col gap-1">
        <div className="flex flex-wrap items-center gap-3">
          <h1 className="text-2xl font-semibold wrap-anywhere">{tenant.name}</h1>
          <TenantStatus status={tenant.status} />
        </div>
        <p className="text-sm text-fg-muted wrap-anywhere">
          {tenant.slug} · {intl.formatMessage({ id: "tenants.id" })}: {tenant.id}
        </p>
      </header>
      {said}
      <Card title={intl.formatMessage({ id: "plan.title" })}>
        <div className="flex flex-col items-start gap-4">
          <PlanFacts tenant={tenant} />
          {isErased && <p>{intl.formatMessage({ id: "change.error.tenant_erased" })}</p>}
          {!isErased && !isChanging && (
            <Button
              ref={opener}
              onClick={() => {
                setMade(undefined);
                setChanging(true);
              }}
            >
              {intl.formatMessage({ id: "change.open" })}
            </Button>
          )}
        </div>
      </Card>
      {isChanging && (
        <ChangePlan
          read={state.read}
          onRead={show}
          onMade={(by, latest) => {
            setChanging(false);
            setMade(by);
            if (latest === undefined) readAgain();
            else show(latest);
          }}
          onClose={() => {
            setChanging(false);
            requestAnimationFrame(() => opener.current?.focus()); // the button is back with the next render
          }}
        />
      )}
      <Usage tenant={tenant} />
      <FlagsCard tenantId={tenant.id} isErased={isErased} />
      <SupportCard tenantId={tenant.id} isActive={tenant.status === "active"} />
    </div>
  );
}

function Fact({ name, children }: { name: string; children: ReactNode }) {
  return (
    <div>
      <dt className="text-fg-muted">{name}</dt>
      <dd className="font-medium">{children}</dd>
    </div>
  );
}

function PlanFacts({ tenant }: { tenant: TenantDetail }) {
  const intl = useIntl();
  const { date } = useFormat();
  const current = planOf(tenant);
  if (tenant.plan === null || current === undefined)
    return <p>{intl.formatMessage({ id: "plan.none" })}</p>;
  const { since, frozen_plan_years: years } = tenant.plan;
  return (
    <dl className="grid gap-4 sm:grid-cols-2">
      <Fact name={intl.formatMessage({ id: "plan.name" })}>{planName(intl, current.plan)}</Fact>
      <Fact name={intl.formatMessage({ id: "plan.since" })}>{date(new Date(since))}</Fact>
      <Fact name={intl.formatMessage({ id: "change.field.active_series" })}>
        <LimitText change={current} meter="active_series" />
      </Fact>
      <Fact name={intl.formatMessage({ id: "change.field.planner_seats" })}>
        <LimitText change={current} meter="planner_seats" />
      </Fact>
      {years !== null && (
        <Fact name={intl.formatMessage({ id: "plan.frozenYears" })}>
          {intl.formatMessage({ id: "plan.frozenYearsValue" }, { years })}
        </Fact>
      )}
    </dl>
  );
}

function Usage({ tenant }: { tenant: TenantDetail }) {
  const intl = useIntl();
  const { month } = useFormat();
  return (
    <Card title={intl.formatMessage({ id: "usage.title" }, { month: month(`${tenant.month}-01`) })}>
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead className="text-left text-fg-muted">
            <tr>
              {(["usage.meter", "usage.peak", "usage.limit", "usage.state"] as const).map((id) => (
                <th key={id} scope="col" className="py-2 pr-3">
                  {intl.formatMessage({ id })}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {tenant.usage.map((one) => (
              <tr key={one.meter} className="border-t border-line-subtle">
                <th scope="row" className="py-2 pr-3 text-left font-medium">
                  {intl.formatMessage({ id: `meter.${one.meter}` })}
                </th>
                <td className="py-2 pr-3">
                  <Quantity meter={one.meter} value={one.peak} none="usage.notYet" />
                </td>
                <td className="py-2 pr-3">
                  <Quantity meter={one.meter} value={one.limit} none="usage.noLimit" />
                </td>
                <td className="py-2">
                  {one.peak !== null && one.limit !== null && <LimitState state={one.state} />}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Card>
  );
}

const GB = 1_000_000_000;

function Quantity({
  meter,
  value,
  none,
}: {
  meter: Meter["meter"];
  value: number | null;
  none: "usage.notYet" | "usage.noLimit";
}) {
  const intl = useIntl();
  const { number } = useFormat();
  if (value === null) return intl.formatMessage({ id: none });
  if (meter !== "storage_bytes") return number(value);
  return number(value / GB, { style: "unit", unit: "gigabyte", maximumFractionDigits: 2 });
}
