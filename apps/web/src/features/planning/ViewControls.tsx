import { useId, useState } from "react";
import { useIntl } from "react-intl";

import { Button, cx, focusRing, TextField } from "../../design-system";
import { SelectField } from "../../lib/SelectField";
import { useLoad } from "../../lib/useLoad";
import { readChoices } from "./api";
import { levelLabel } from "./messages";
import {
  BUCKETS,
  HIERARCHIES,
  levelName,
  levelsInside,
  rowsOf,
  withFilter,
  withoutFilter,
  type Bucket,
  type Level,
  type Levels,
  type View,
} from "./view";

export interface ViewControlsProps {
  planId: string;
  levels: Levels;
  view: View;
  onView: (view: View) => void;
}

/** What the grid shows: the levels of the rows, the filters and the periods. Closed at first, so that the grid has the
 * screen; its line says what is chosen. */
export function ViewControls({ planId, levels, view, onView }: ViewControlsProps) {
  const intl = useIntl();
  return (
    <details className="rounded-card border border-line-subtle bg-surface-raised">
      <summary className={cx("cursor-pointer rounded-card px-4 py-3 text-sm", focusRing)}>
        <span className="font-semibold">{intl.formatMessage({ id: "planning.view.title" })}</span>{" "}
        <span className="text-fg-muted">
          {intl.formatMessage(
            { id: "planning.view.summary" },
            {
              rows: view.rows.map((row) => levelLabel(intl, row, levels)).join(" › "),
              filters: Object.values(view.filters).flat().length,
              periods: intl.formatMessage({ id: `planning.bucket.${view.bucket ?? "own"}` }),
              window: view.first !== undefined || view.last !== undefined ? "yes" : "no",
            },
          )}
        </span>
      </summary>
      <div className="flex flex-col gap-4 px-4 pb-4">
        <Rows levels={levels} view={view} onView={onView} />
        <Filters planId={planId} levels={levels} view={view} onView={onView} />
        <Periods view={view} onView={onView} />
      </div>
    </details>
  );
}

type PartProps = Omit<ViewControlsProps, "planId">;

function Rows({ levels, view, onView }: PartProps) {
  const intl = useIntl();
  // The rows open now are of the levels before: none stays open.
  const show = (rows: Level[]) => {
    onView({ ...view, rows, open: [] });
  };
  const inside = levelsInside(view.rows, levels);
  return (
    <div className="flex flex-wrap items-end gap-3">
      <Chips
        label={intl.formatMessage({ id: "planning.view.rows" })}
        chips={view.rows.map((row) => ({
          key: levelName(row),
          text: levelLabel(intl, row, levels),
          onRemove:
            view.rows.length === 1
              ? undefined
              : () => {
                  show(view.rows.filter((one) => one !== row));
                },
        }))}
      />
      {inside.length > 0 && (
        <SelectField
          label={intl.formatMessage({ id: "planning.view.addLevel" })}
          value=""
          onChange={(name) => {
            show([...view.rows, ...rowsOf(name)]);
          }}
        >
          <option value="">{intl.formatMessage({ id: "planning.view.choose" })}</option>
          {inside.map((level) => (
            <option key={levelName(level)} value={levelName(level)}>
              {levelLabel(intl, level, levels)}
            </option>
          ))}
        </SelectField>
      )}
    </div>
  );
}

function Filters({ planId, levels, view, onView }: ViewControlsProps) {
  const intl = useIntl();
  const list = useId();
  const [level, setLevel] = useState("");
  const [typed, setTyped] = useState("");
  const choices = useLoad(
    () => (level === "" ? Promise.resolve([]) : readChoices(planId, level)),
    JSON.stringify([planId, level]),
  );
  const code = typed.trim();
  const chips = Object.entries(view.filters).flatMap(([name, codes]) =>
    codes.map((one) => ({
      key: `${name} ${one}`,
      text: `${rowsOf(name)
        .map((row) => levelLabel(intl, row, levels))
        .join("")} = ${one}`,
      onRemove: () => {
        onView(withoutFilter(view, name, one));
      },
    })),
  );
  return (
    <div className="flex flex-col gap-3">
      <form
        className="flex flex-wrap items-end gap-3"
        onSubmit={(event) => {
          event.preventDefault();
          if (level === "" || code === "") return;
          onView(withFilter(view, level, code));
          setTyped("");
        }}
      >
        <SelectField
          label={intl.formatMessage({ id: "planning.view.filterLevel" })}
          value={level}
          onChange={(name) => {
            setLevel(name);
            setTyped("");
          }}
        >
          <option value="">{intl.formatMessage({ id: "planning.view.choose" })}</option>
          {HIERARCHIES.flatMap((hierarchy) =>
            levels[hierarchy].map(({ level: one }) => {
              const row = { hierarchy, level: one };
              return (
                <option key={levelName(row)} value={levelName(row)}>
                  {levelLabel(intl, row, levels)}
                </option>
              );
            }),
          )}
        </SelectField>
        <TextField
          label={intl.formatMessage({ id: "planning.view.filterCode" })}
          value={typed}
          maxLength={64}
          list={list}
          disabled={level === ""}
          onChange={(event) => {
            setTyped(event.target.value);
          }}
        />
        <datalist id={list}>
          {choices.kind === "ready" &&
            choices.value.map((row) =>
              row.code === null ? null : (
                <option key={row.code} value={row.code}>
                  {row.name ?? row.code}
                </option>
              ),
            )}
        </datalist>
        <Button type="submit" variant="secondary" disabled={level === "" || code === ""}>
          {intl.formatMessage({ id: "planning.view.addFilter" })}
        </Button>
      </form>
      {chips.length > 0 && (
        <Chips label={intl.formatMessage({ id: "planning.view.filters" })} chips={chips} />
      )}
    </div>
  );
}

function Periods({ view, onView }: Pick<ViewControlsProps, "view" | "onView">) {
  const intl = useIntl();
  const day = (name: "first" | "last") => (
    <TextField
      key={`${name} ${view[name] ?? ""}`}
      type="date"
      label={intl.formatMessage({ id: `planning.view.${name}` })}
      defaultValue={view[name] ?? ""}
      // Not while the year is being typed.
      onBlur={(event) => {
        const value = event.target.value || undefined;
        if (value !== view[name] && event.target.validity.valid) onView({ ...view, [name]: value });
      }}
      min="1900-01-01"
      max="2199-12-31"
    />
  );
  return (
    <div className="flex flex-wrap items-end gap-3">
      <SelectField
        label={intl.formatMessage({ id: "planning.view.bucket" })}
        value={view.bucket ?? ""}
        onChange={(value) => {
          onView({ ...view, bucket: value === "" ? undefined : (value as Bucket) });
        }}
      >
        <option value="">{intl.formatMessage({ id: "planning.bucket.own" })}</option>
        {BUCKETS.map((bucket) => (
          <option key={bucket} value={bucket}>
            {intl.formatMessage({ id: `planning.bucket.${bucket}` })}
          </option>
        ))}
      </SelectField>
      {day("first")}
      {day("last")}
    </div>
  );
}

interface Chip {
  key: string;
  text: string;
  onRemove: (() => void) | undefined;
}

function Chips({ label, chips }: { label: string; chips: Chip[] }) {
  const intl = useIntl();
  const id = useId();
  return (
    <div className="flex flex-col gap-1">
      <p id={id} className="text-sm font-medium">
        {label}
      </p>
      <ul aria-labelledby={id} className="flex flex-wrap items-center gap-2">
        {chips.map(({ key, text, onRemove }) => (
          <li
            key={key}
            className="flex h-10 items-center gap-1 rounded-control border border-line px-3 text-sm"
          >
            {text}
            {onRemove !== undefined && (
              <Button
                size="sm"
                variant="ghost"
                aria-label={intl.formatMessage({ id: "planning.view.remove" }, { name: text })}
                onClick={onRemove}
              >
                <span aria-hidden="true">×</span>
              </Button>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}
