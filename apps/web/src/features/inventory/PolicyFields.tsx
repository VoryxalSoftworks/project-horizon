import { useIntl } from "react-intl";
import { Button, TextField } from "@horizon/web-kit/design-system";

import { DAYS, fieldOf, type PolicyDraft, type Problems } from "./simulationForm";
import type { Segment } from "./simulations";

export interface PolicyFieldsProps {
  policy: PolicyDraft;
  /** Its place in the form, from 1. */
  place: number;
  /** The segments of the scope. */
  segments: readonly Segment[];
  problems: Problems;
  onChange: (policy: PolicyDraft) => void;
  /** Undefined for the only one. */
  onRemove?: () => void;
  /** Takes the focus as it appears. */
  added: boolean;
}

/** One policy of the form: its name and what it changes. */
export function PolicyFields({
  policy,
  place,
  segments,
  problems,
  onChange,
  onRemove,
  added,
}: PolicyFieldsProps) {
  const intl = useIntl();
  const errorOf = (field: string) => {
    const problem = problems[field];
    return problem && intl.formatMessage({ id: `simulations.problem.${problem}` });
  };
  return (
    <fieldset className="flex flex-col gap-4 rounded-card border border-line-subtle p-4">
      <legend className="px-1 font-semibold">
        {intl.formatMessage({ id: "simulations.policy" }, { place })}
      </legend>
      <TextField
        className="max-w-md"
        label={intl.formatMessage({ id: "simulations.policy.name" })}
        hint={intl.formatMessage({ id: "simulations.policy.nameHint" })}
        error={errorOf(fieldOf(policy, "name"))}
        value={policy.name}
        autoComplete="off"
        // eslint-disable-next-line jsx-a11y/no-autofocus -- the person has just asked for this policy
        autoFocus={added}
        onChange={(event) => {
          onChange({ ...policy, name: event.target.value });
        }}
      />
      <div className="grid gap-4 sm:grid-cols-3">
        {DAYS.map((field) => (
          <TextField
            key={field}
            label={intl.formatMessage({ id: `simulations.policy.${field}` })}
            error={errorOf(fieldOf(policy, field))}
            value={policy.days[field]}
            inputMode="decimal"
            autoComplete="off"
            onChange={(event) => {
              onChange({ ...policy, days: { ...policy.days, [field]: event.target.value } });
            }}
          />
        ))}
      </div>
      <fieldset>
        <legend className="mb-2 text-sm font-medium">
          {intl.formatMessage({ id: "simulations.policy.levels" })}
        </legend>
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
          {segments.map((segment) => (
            <TextField
              key={segment}
              label={intl.formatMessage({ id: "simulations.policy.level" }, { segment })}
              error={errorOf(fieldOf(policy, segment))}
              value={policy.levels[segment] ?? ""}
              inputMode="decimal"
              autoComplete="off"
              onChange={(event) => {
                onChange({
                  ...policy,
                  levels: { ...policy.levels, [segment]: event.target.value },
                });
              }}
            />
          ))}
        </div>
      </fieldset>
      {onRemove !== undefined && (
        <Button size="sm" variant="secondary" className="self-start" onClick={onRemove}>
          {intl.formatMessage({ id: "simulations.policy.remove" }, { place })}
        </Button>
      )}
    </fieldset>
  );
}
