import { useId, type ComponentProps } from "react";

import { cx, focusRing } from "../cx";

export interface TextFieldProps extends ComponentProps<"input"> {
  label: string;
  /** Help shown under the field and announced with it. */
  hint?: string;
  /** Marks the field invalid and says why; the text, not the colour, carries the meaning. */
  error?: string;
}

export function TextField({ label, hint, error, id, className, ...props }: TextFieldProps) {
  const generated = useId();
  const inputId = id ?? generated;
  const hintId = `${inputId}-hint`;
  const errorId = `${inputId}-error`;
  const describedBy = [hint !== undefined && hintId, error !== undefined && errorId]
    .filter(Boolean)
    .join(" ");

  return (
    <div className={cx("flex flex-col gap-1", className)}>
      <label htmlFor={inputId} className="text-sm font-medium text-fg">
        {label}
      </label>
      <input
        id={inputId}
        aria-describedby={describedBy || undefined}
        aria-invalid={error !== undefined || undefined}
        className={cx(
          "h-10 rounded-control border bg-surface px-3 text-sm text-fg placeholder:text-fg-muted",
          "disabled:opacity-50",
          error === undefined ? "border-line" : "border-danger",
          focusRing,
        )}
        {...props}
      />
      {hint !== undefined && (
        <p id={hintId} className="text-sm text-fg-muted">
          {hint}
        </p>
      )}
      {error !== undefined && (
        <p id={errorId} className="text-sm font-medium text-danger">
          {error}
        </p>
      )}
    </div>
  );
}
