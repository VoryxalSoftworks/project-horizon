import { useId, useState } from "react";
import { useIntl } from "react-intl";

import { cx, focusRing, TextField } from "../../design-system";
import { ActionForm } from "../../lib/ActionForm";
import { useFormat } from "../../lib/format";
import { useLoad } from "../../lib/useLoad";
import type { Plan } from "./api";
import { copyPlan, forecastsFor, type Run } from "./lifecycle";
import { errorMessage } from "./messages";
import { REPLACED, useMaking } from "./useMaking";

export interface NewVersionProps {
  /** The version whose edits the new one starts with. */
  plan: Plan;
  onMade: (plan: Plan) => void;
  onClose: () => void;
  /** While the version is being made, which closing would not stop. */
  onSending: (sending: boolean) => void;
}

/** Makes a version from an earlier one, on the same forecast or on the one that its scope has published since. */
export function NewVersion({ plan, onMade, onClose, onSending }: NewVersionProps) {
  const intl = useIntl();
  const [attempt, setAttempt] = useState(0);
  const forecasts = useLoad(() => forecastsFor(plan), JSON.stringify([plan.id, attempt]));
  const [name, setName] = useState("");
  const [missing, setMissing] = useState(false);
  const [onSame, setOnSame] = useState(false);
  const { code, clear, make } = useMaking(onMade, onSending);

  if (forecasts.kind !== "ready")
    return <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>;
  const { own, newer, known } = forecasts.value;

  async function submit() {
    const given = name.trim();
    setMissing(given === "");
    clear();
    if (given === "") return;
    const run = onSame ? undefined : newer?.id;
    const refused = await make([run, given], (key) => copyPlan(plan.id, given, run, key));
    if (refused !== undefined && REPLACED.has(refused)) setAttempt((before) => before + 1);
  }

  return (
    <ActionForm
      label={intl.formatMessage({ id: "planning.copy.title" })}
      action={intl.formatMessage({ id: "planning.copy.create" })}
      code={code}
      message={errorMessage}
      onSubmit={submit}
      onClose={onClose}
    >
      <TextField
        label={intl.formatMessage({ id: "planning.plans.name" })}
        value={name}
        maxLength={200}
        autoComplete="off"
        error={missing ? intl.formatMessage({ id: "planning.copy.nameMissing" }) : undefined}
        onChange={(event) => {
          setName(event.target.value);
        }}
      />
      {newer === undefined ? (
        <p>{intl.formatMessage({ id: known ? "planning.copy.only" : "planning.copy.unknown" })}</p>
      ) : (
        <fieldset className="flex flex-col gap-3">
          <legend className="mb-2 font-medium">
            {intl.formatMessage({ id: "planning.copy.forecast" })}
          </legend>
          <Choice
            kind="newer"
            run={newer}
            checked={!onSame}
            onChoose={() => {
              setOnSame(false);
            }}
          />
          <Choice
            kind="same"
            run={own}
            checked={onSame}
            onChoose={() => {
              setOnSame(true);
            }}
          />
        </fieldset>
      )}
      <p className="text-fg-muted">{intl.formatMessage({ id: "planning.copy.about" })}</p>
    </ActionForm>
  );
}

interface ChoiceProps {
  kind: "newer" | "same";
  /** Undefined when it could not be read. */
  run?: Run;
  checked: boolean;
  onChoose: () => void;
}

/** A forecast that the version can stand on, and what that does to its edits. */
function Choice({ kind, run, checked, onChoose }: ChoiceProps) {
  const intl = useIntl();
  const { day, number } = useFormat();
  const id = useId();
  return (
    <div className="flex items-start gap-2">
      <input
        id={id}
        type="radio"
        name="forecast"
        className={cx("mt-1 accent-accent", focusRing)}
        checked={checked}
        aria-describedby={`${id}-about`}
        onChange={onChoose}
      />
      <div>
        <label htmlFor={id} className="font-medium">
          {intl.formatMessage({ id: `planning.copy.${kind}` })}
        </label>
        <p id={`${id}-about`} className="text-fg-muted">
          {run !== undefined &&
            `${intl.formatMessage(
              { id: "planning.copy.run" },
              { first: day(run.as_of), horizon: number(run.horizon) },
            )} `}
          {intl.formatMessage({ id: `planning.copy.${kind}About` })}
        </p>
      </div>
    </div>
  );
}
