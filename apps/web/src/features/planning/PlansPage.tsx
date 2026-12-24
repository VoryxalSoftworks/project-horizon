import { Link } from "@tanstack/react-router";
import { useRef, useState } from "react";
import { useIntl } from "react-intl";

import { Badge, Button, Card } from "../../design-system";
import { Failure } from "../../lib/Failure";
import { useFormat } from "../../lib/format";
import { MoreButton } from "../../lib/MoreButton";
import { usePages } from "../../lib/usePages";
import { listPlans, type Plan } from "./api";
import { errorMessage, statusName } from "./messages";
import { NewPlan } from "./NewPlan";

export interface PlansPageProps {
  canCreate: boolean;
  onMade: (plan: Plan) => void;
}

/** The tenant's plan versions, newest first; each opens its grid. */
export function PlansPage({ canCreate, onMade }: PlansPageProps) {
  const intl = useIntl();
  const { date } = useFormat();
  const [creating, setCreating] = useState(false);
  const [sending, setSending] = useState(false);
  const opener = useRef<HTMLButtonElement>(null);
  const [attempt, setAttempt] = useState(0);
  const plans = usePages(listPlans, String(attempt));

  return (
    <div className="flex max-w-5xl flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-semibold">{intl.formatMessage({ id: "planning.title" })}</h1>
        {canCreate && (
          <Button
            ref={opener}
            aria-expanded={creating}
            disabled={sending}
            onClick={() => {
              setCreating((before) => !before);
            }}
          >
            {intl.formatMessage({ id: "planning.new.title" })}
          </Button>
        )}
      </div>
      {creating && (
        <Card title={intl.formatMessage({ id: "planning.new.title" })}>
          <NewPlan
            onMade={onMade}
            onSending={setSending}
            onClose={() => {
              setCreating(false);
              opener.current?.focus();
            }}
          />
        </Card>
      )}
      {plans.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {plans.state === "failed" && (
        <Failure
          message={errorMessage}
          code={plans.code ?? "unexpected"}
          onRetry={() => {
            setAttempt((before) => before + 1);
          }}
        />
      )}
      {plans.state === "ready" && plans.items.length === 0 && (
        <p>{intl.formatMessage({ id: "planning.plans.empty" })}</p>
      )}
      {plans.items.length > 0 && (
        <Card>
          <table className="w-full text-sm">
            <thead className="text-left text-fg-muted">
              <tr>
                <th scope="col">{intl.formatMessage({ id: "planning.plans.name" })}</th>
                <th scope="col">{intl.formatMessage({ id: "planning.plans.scope" })}</th>
                <th scope="col">{intl.formatMessage({ id: "planning.plans.version" })}</th>
                <th scope="col">{intl.formatMessage({ id: "planning.plans.status" })}</th>
                <th scope="col">{intl.formatMessage({ id: "planning.plans.created" })}</th>
              </tr>
            </thead>
            <tbody>
              {plans.items.map((plan) => (
                <tr key={plan.id} className="border-t border-line-subtle">
                  <th scope="row" className="py-2 text-left font-normal">
                    <Link
                      to="/plans/$planId"
                      params={{ planId: plan.id }}
                      className="text-accent underline"
                    >
                      {plan.name}
                    </Link>
                  </th>
                  <td>{plan.scope}</td>
                  <td>{plan.version}</td>
                  <td>
                    <Badge tone={plan.status === "published" ? "success" : "neutral"}>
                      {statusName(intl, plan.status)}
                    </Badge>
                  </td>
                  <td>{date(new Date(plan.created_at))}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <MoreButton message={errorMessage} pages={plans} />
        </Card>
      )}
    </div>
  );
}
