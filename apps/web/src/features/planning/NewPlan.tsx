import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { useIntl } from "react-intl";

import { TextField } from "../../design-system";
import { ActionForm } from "../../lib/ActionForm";
import { Failure } from "../../lib/Failure";
import { useFormat } from "../../lib/format";
import { SelectField } from "../../lib/SelectField";
import { useLoad } from "../../lib/useLoad";
import type { Plan } from "./api";
import { createPlan, currentRuns, openPlansOn, type Run } from "./lifecycle";
import { errorMessage, statusName } from "./messages";
import { REPLACED, useMaking } from "./useMaking";

export interface NewPlanProps {
  onMade: (plan: Plan) => void;
  onClose: () => void;
  /** While the plan is being made, which closing would not stop. */
  onSending: (sending: boolean) => void;
}

/** Makes a plan from the published forecast of a scope. */
export function NewPlan({ onMade, onClose, onSending }: NewPlanProps) {
  const intl = useIntl();
  const [attempt, setAttempt] = useState(0);
  const runs = useLoad(currentRuns, String(attempt));
  const [scope, setScope] = useState<string>();
  const [name, setName] = useState("");
  const [missing, setMissing] = useState(false);
  const { code, failures, clear, make } = useMaking(onMade, onSending);

  if (runs.kind === "loading")
    return <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>;
  const reload = () => {
    setAttempt((before) => before + 1);
  };
  if (runs.kind === "failed")
    return <Failure message={errorMessage} code={runs.code} onRetry={reload} />;
  const [first] = runs.value;
  // Once a scope is chosen or sent, never another in its place.
  const run = scope === undefined ? first : runs.value.find((one) => one.scope === scope);
  if (first === undefined) return <p>{intl.formatMessage({ id: "planning.new.noRun" })}</p>;

  async function submit(from: Run | undefined) {
    const given = name.trim();
    setMissing(given === "");
    clear();
    if (given === "" || from === undefined) return;
    setScope(from.scope);
    const refused = await make([from.id, given], (key) => createPlan(from.id, given, key));
    if (refused !== undefined && REPLACED.has(refused)) reload();
  }

  return (
    <ActionForm
      label={intl.formatMessage({ id: "planning.new.title" })}
      action={intl.formatMessage({ id: "planning.new.create" })}
      code={code}
      message={errorMessage}
      onSubmit={() => submit(run)}
      onClose={onClose}
    >
      <SelectField
        label={intl.formatMessage({ id: "planning.plans.scope" })}
        value={run?.scope ?? ""}
        onChange={setScope}
        error={run === undefined ? intl.formatMessage({ id: "planning.new.scopeGone" }) : undefined}
      >
        {run === undefined && (
          <option value="">{intl.formatMessage({ id: "planning.view.choose" })}</option>
        )}
        {runs.value.map((one) => (
          <option key={one.scope} value={one.scope}>
            {one.scope}
          </option>
        ))}
      </SelectField>
      {/* Read again after a failure: a plan whose answer was lost is there. */}
      {run !== undefined && <RunFacts key={`${run.id} ${String(failures)}`} run={run} />}
      <TextField
        label={intl.formatMessage({ id: "planning.plans.name" })}
        value={name}
        maxLength={200}
        autoComplete="off"
        error={missing ? intl.formatMessage({ id: "planning.new.nameMissing" }) : undefined}
        onChange={(event) => {
          setName(event.target.value);
        }}
      />
      <p className="text-fg-muted">{intl.formatMessage({ id: "planning.new.fixed" })}</p>
    </ActionForm>
  );
}

/** The forecast that the plan is made from, and the plans on it that are not finished. */
function RunFacts({ run }: { run: Run }) {
  const intl = useIntl();
  const { day, number } = useFormat();
  const plans = useLoad(() => openPlansOn(run), run.id);
  return (
    <div className="flex flex-col gap-2">
      <p>
        {intl.formatMessage(
          { id: "planning.new.run" },
          { first: day(run.as_of), horizon: number(run.horizon) },
        )}
      </p>
      {plans.kind === "loading" && (
        <p role="status">{intl.formatMessage({ id: "planning.new.openLoading" })}</p>
      )}
      {plans.kind === "failed" && <p>{intl.formatMessage({ id: "planning.new.openUnknown" })}</p>}
      {plans.kind === "ready" && plans.value.length > 0 && (
        <>
          <p>{intl.formatMessage({ id: "planning.new.open" }, { count: plans.value.length })}</p>
          <ul className="list-disc pl-5">
            {plans.value.map((plan) => (
              <li key={plan.id}>
                <Link
                  to="/plans/$planId"
                  params={{ planId: plan.id }}
                  className="text-accent underline"
                >
                  {plan.name}
                </Link>{" "}
                ({statusName(intl, plan.status)})
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}
