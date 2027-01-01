import { useId, type Ref } from "react";
import { cx, focusRing } from "@horizon/web-kit/design-system";

interface LinesFieldProps {
  ref?: Ref<HTMLTextAreaElement>;
  label: string;
  hint: string;
  error?: string;
  rows: number;
  value: string;
  onChange: (value: string) => void;
}

/** Codes, one in each line: a column of a spreadsheet can be pasted. */
export function LinesField({ ref, label, hint, error, rows, value, onChange }: LinesFieldProps) {
  const id = useId();
  return (
    <div className="flex flex-col gap-1">
      <label htmlFor={id} className="text-sm font-medium">
        {label}
      </label>
      <textarea
        ref={ref}
        id={id}
        rows={rows}
        spellCheck={false}
        value={value}
        aria-invalid={error !== undefined || undefined}
        aria-describedby={cx(`${id}-hint`, error !== undefined && `${id}-error`)}
        className={cx(
          "rounded-control border bg-surface px-3 py-2 font-mono text-sm text-fg",
          error === undefined ? "border-line" : "border-danger",
          focusRing,
        )}
        onChange={(event) => {
          onChange(event.target.value);
        }}
      />
      <p id={`${id}-hint`} className="text-sm text-fg-muted">
        {hint}
      </p>
      {error !== undefined && (
        <p id={`${id}-error`} className="text-sm font-medium text-danger">
          {error}
        </p>
      )}
    </div>
  );
}
