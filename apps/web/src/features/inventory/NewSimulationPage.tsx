import { Link } from "@tanstack/react-router";
import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";
import {
  Button,
  Card,
  cx,
  focusRing,
  SelectField,
  TextField,
} from "@horizon/web-kit/design-system";
import { ApiError, Failure, useFormat, useLoad } from "@horizon/web-kit/lib";

import { readNumber } from "../../lib/readNumber";
import { simulationError } from "./messages";
import { PolicyFields } from "./PolicyFields";
import {
  draftOf,
  emptyPolicy,
  MOST_POLICIES,
  requestOf,
  segmentsOf,
  type Draft,
  type Problems,
} from "./simulationForm";
import { askSimulation, readStart, SEGMENTS, type Segment, type Start } from "./simulations";

export interface NewSimulationPageProps {
  /** The run to start with. */
  run?: string;
  /** The earlier simulation to start with. */
  from?: string;
  onAsked: (simulationId: string) => void;
}

/** Asks for a simulation: of which run, on what, and the policies to compare with the current one. */
export function NewSimulationPage({ run, from, onAsked }: NewSimulationPageProps) {
  const intl = useIntl();
  const [attempt, setAttempt] = useState(0);
  const heading = useRef<HTMLHeadingElement>(null);
  const what = JSON.stringify([run, from]);
  const start = useLoad(() => readStart(run, from), `${what} ${String(attempt)}`);
  return (
    <div className="flex max-w-3xl flex-col gap-4">
      <Link to="/inventory/simulations" className="text-sm text-accent underline">
        {intl.formatMessage({ id: "simulations.toList" })}
      </Link>
      <h1 ref={heading} tabIndex={-1} className="text-2xl font-semibold focus:outline-none">
        {intl.formatMessage({ id: "simulations.new" })}
      </h1>
      <p className="text-fg-muted">{intl.formatMessage({ id: "simulations.newAbout" })}</p>
      {start.kind === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {start.kind === "failed" && (
        <Failure
          code={start.code}
          message={simulationError}
          onRetry={() => {
            setAttempt((before) => before + 1);
            heading.current?.focus(); // the button that asked for it goes
          }}
        />
      )}
      {start.kind === "ready" && start.value.runs.length === 0 && (
        <p>
          {intl.formatMessage({ id: "simulations.noRun" })}{" "}
          <Link to="/forecast-runs" className="text-accent underline">
            {intl.formatMessage({ id: "review.runs.title" })}
          </Link>
        </p>
      )}
      {start.kind === "ready" && start.value.runs.length > 0 && (
        <Form key={what} start={start.value} onAsked={onAsked} />
      )}
    </div>
  );
}

function Form({ start, onAsked }: { start: Start; onAsked: (simulationId: string) => void }) {
  const intl = useIntl();
  const { day, number } = useFormat();
  const [draft, setDraft] = useState<Draft>(() =>
    draftOf(start.runId ?? (start.runGone ? "" : (start.runs[0]?.id ?? "")), start.from, (value) =>
      number(value, { maximumFractionDigits: 10, useGrouping: false }),
    ),
  );
  const [problems, setProblems] = useState<Problems>({});
  const [checks, setChecks] = useState(0); // how many times something was found wrong
  const [code, setCode] = useState<string>();
  const [sending, setSending] = useState(false);
  const [added, setAdded] = useState<number>();
  const lastKey = useRef(draft.policies.length - 1); // never used again: what is wrong is kept by it
  const sent = useRef({ content: "", key: "" });
  const form = useRef<HTMLFormElement>(null);
  const add = useRef<HTMLButtonElement>(null);
  const here = useRef(false);
  useEffect(() => {
    here.current = true;
    return () => {
      here.current = false;
    };
  }, []);
  useLayoutEffect(() => {
    if (checks > 0) form.current?.querySelector<HTMLElement>("[aria-invalid=true]")?.focus();
  }, [checks]);

  const change = (part: Partial<Draft>) => {
    setDraft((before) => ({ ...before, ...part }));
  };
  const send = async () => {
    if (sending) return;
    const made = requestOf(
      draft,
      (text) => readNumber(text, intl.formatNumberToParts(12345.6)),
      intl.formatMessage({ id: "simulations.current" }),
    );
    setCode(undefined);
    if ("problems" in made) {
      setProblems(made.problems);
      setChecks((before) => before + 1);
      return;
    }
    setProblems({});
    setSending(true);
    // The key is of what the form says: sent again after a lost answer, it is the same simulation.
    const content = JSON.stringify(made.request);
    if (sent.current.content !== content) sent.current = { content, key: crypto.randomUUID() };
    try {
      const id = await askSimulation(made.request, sent.current.key);
      if (here.current) onAsked(id); // the person may have gone elsewhere
    } catch (error) {
      setCode(error instanceof ApiError ? error.code : "unexpected");
      setSending(false);
    }
  };

  const { policies } = draft;
  const wrongRun = problems.run !== undefined && draft.runId === "";
  return (
    <form
      ref={form}
      noValidate
      className="flex flex-col gap-5"
      onSubmit={(event) => {
        event.preventDefault();
        void send();
      }}
    >
      <Card title={intl.formatMessage({ id: "simulations.on" })}>
        <div className="flex flex-col gap-4">
          <SelectField
            label={intl.formatMessage({ id: "simulations.run" })}
            value={draft.runId}
            error={
              wrongRun ? intl.formatMessage({ id: "simulations.problem.runMissing" }) : undefined
            }
            onChange={(runId) => {
              change({ runId });
            }}
          >
            {draft.runId === "" && (
              <option value="">{intl.formatMessage({ id: "inventory.choose" })}</option>
            )}
            {start.runs.map((one) => (
              <option key={one.id} value={one.id}>
                {intl.formatMessage(
                  { id: "simulations.runName" },
                  {
                    scope: one.scope,
                    first: day(one.as_of),
                    made: intl.formatDate(one.created_at, {
                      dateStyle: "short",
                      timeStyle: "short",
                    }),
                  },
                )}
              </option>
            ))}
          </SelectField>
          {start.runGone && draft.runId === "" && (
            <p role="status">{intl.formatMessage({ id: "simulations.runGone" })}</p>
          )}
          <SegmentChoice
            chosen={draft.segments}
            onChange={(segments) => {
              change({ segments });
            }}
          />
          <div className="grid gap-4 sm:grid-cols-2">
            <TextField
              label={intl.formatMessage({ id: "simulations.location" })}
              hint={intl.formatMessage({ id: "simulations.codeHint" })}
              value={draft.location}
              maxLength={256}
              autoComplete="off"
              onChange={(event) => {
                change({ location: event.target.value });
              }}
            />
            <TextField
              label={intl.formatMessage({ id: "inventory.item" })}
              hint={intl.formatMessage({ id: "simulations.codeHint" })}
              value={draft.item}
              maxLength={256}
              autoComplete="off"
              onChange={(event) => {
                change({ item: event.target.value });
              }}
            />
          </div>
        </div>
      </Card>
      <Card title={intl.formatMessage({ id: "simulations.policies" })}>
        <div className="flex flex-col gap-4">
          <p className="text-fg-muted">{intl.formatMessage({ id: "simulations.policiesAbout" })}</p>
          {policies.map((policy, at) => (
            <PolicyFields
              key={policy.key}
              policy={policy}
              place={at + 1}
              segments={segmentsOf(draft)}
              problems={problems}
              added={policy.key === added}
              onChange={(now) => {
                change({ policies: policies.map((one) => (one.key === now.key ? now : one)) });
              }}
              onRemove={
                policies.length === 1
                  ? undefined
                  : () => {
                      change({ policies: policies.filter((one) => one !== policy) });
                      add.current?.focus(); // the button that asked for it goes with the policy
                    }
              }
            />
          ))}
          <Button
            ref={add}
            variant="secondary"
            className="self-start"
            aria-disabled={policies.length >= MOST_POLICIES}
            onClick={() => {
              if (policies.length >= MOST_POLICIES) return;
              lastKey.current += 1;
              const key = lastKey.current;
              setAdded(key);
              change({ policies: [...policies, emptyPolicy(key)] });
            }}
          >
            {intl.formatMessage(
              { id: "simulations.policy.add" },
              { most: MOST_POLICIES, full: String(policies.length >= MOST_POLICIES) },
            )}
          </Button>
        </div>
      </Card>
      {code !== undefined && (
        <p role="alert" className="text-sm font-medium text-danger">
          {intl.formatMessage({ id: simulationError(code) })}{" "}
          {code === "simulation_running" && (
            <Link to="/inventory/simulations" className="underline">
              {intl.formatMessage({ id: "simulations.toRunning" })}
            </Link>
          )}
        </p>
      )}
      <Button type="submit" className="self-start" aria-disabled={sending}>
        {intl.formatMessage({ id: "simulations.ask" })}
      </Button>
    </form>
  );
}

function SegmentChoice({
  chosen,
  onChange,
}: {
  chosen: Segment[];
  onChange: (segments: Segment[]) => void;
}) {
  const intl = useIntl();
  const id = useId();
  return (
    <fieldset aria-describedby={`${id}-hint`}>
      <legend className="text-sm font-medium">
        {intl.formatMessage({ id: "simulations.segments" })}
      </legend>
      <div className="mt-2 grid w-max grid-cols-3 gap-x-6 gap-y-2">
        {SEGMENTS.map((segment) => (
          <label key={segment} className="flex items-center gap-2 text-sm">
            <input
              type="checkbox"
              className={cx("accent-accent", focusRing)}
              checked={chosen.includes(segment)}
              onChange={(event) => {
                onChange(
                  event.target.checked
                    ? [...chosen, segment]
                    : chosen.filter((one) => one !== segment),
                );
              }}
            />
            {segment}
          </label>
        ))}
      </div>
      <p id={`${id}-hint`} className="mt-2 text-sm text-fg-muted">
        {intl.formatMessage({ id: "simulations.segmentsHint" })}{" "}
        {intl.formatMessage({ id: "inventory.segments" })}
      </p>
    </fieldset>
  );
}
