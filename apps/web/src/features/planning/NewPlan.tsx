import { Link } from "@tanstack/react-router";
import { useRef, useState } from "react";
import { useIntl } from "react-intl";

import { TextField } from "../../design-system";
import { ActionForm } from "../../lib/ActionForm";
import { ApiError } from "../../lib/apiError";
import { Failure } from "../../lib/Failure";
import { useFormat } from "../../lib/format";
import { SelectField } from "../../lib/SelectField";
import { useLoad } from "../../lib/useLoad";
import type { Plan } from "./api";
import { createPlan, currentRuns, openPlansOn, type Run } from "./lifecycle";
import { errorMessage, statusName } from "./messages";

export interface NewPlanProps {
  onMade: (plan: Plan) => void;
  onClose: () => void;
}

/** The run is not its scope's published one any more. */
const REPLACED = new Set(["run_not_published", "run_not_found"]);

/** Makes a plan from the published forecast of a scope. */
export function NewPlan({ onMade, onClose }: NewPlanProps) {
  const intl = useIntl();
  const [attempt, setAttempt] = useState(0);
  const runs = useLoad(currentRuns, String(attempt));
  const [scope, setScope] = useState<string>();
  const [name, setName] = useState("");
  const [missing, setMissing] = useState(false);
  const [code, setCode] = useState<string>();
  // One key for one plan: sent again after an answer that was lost, it makes no second one.
  const sent = useRef({ content: "", key: "" });

  if (runs.kind === "loading")
    return <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>;
  const reload = () => {
    setAttempt((before) => before + 1);
  };
  if (runs.kind === "failed")
    return <Failure message={errorMessage} code={runs.code} onRetry={reload} />;
  const run = runs.value.find((one) => one.scope === scope) ?? runs.value[0];
  if (run === undefined) return <p>{intl.formatMessage({ id: "planning.new.noRun" })}</p>;

  async function submit(from: Run) {
    const given = name.trim();
    setMissing(given === "");
    setCode(undefined);
    if (given === "") return;
    const content = JSON.stringify([from.id, given]);
    if (sent.current.content !== content) sent.current = { content, key: crypto.randomUUID() };
    try {
      onMade(await createPlan(from.id, given, sent.current.key));
    } catch (error) {
      const refused = error instanceof ApiError ? error.code : "unexpected";
      setCode(refused);
      if (REPLACED.has(refused)) reload();
    }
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
        value={run.scope}
        onChange={setScope}
      >
        {runs.value.map((one) => (
          <option key={one.scope} value={one.scope}>
            {one.scope}
          </option>
        ))}
      </SelectField>
      <RunFacts key={run.id} run={run} />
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
