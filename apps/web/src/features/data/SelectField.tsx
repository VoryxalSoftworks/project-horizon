import { useId, type ReactNode } from "react";

import { cx, focusRing } from "../../design-system";

export interface SelectFieldProps {
  label: string;
  value: string;
  onChange: (value: string) => void;
  error?: string;
  disabled?: boolean;
  children: ReactNode;
}

/** A labelled native select, with its error under it and announced with it. */
export function SelectField({
  label,
  value,
  onChange,
  error,
  disabled,
  children,
}: SelectFieldProps) {
  const id = useId();
  return (
    <div className="flex flex-col gap-1">
      <label htmlFor={id} className="text-sm font-medium text-fg">
        {label}
      </label>
      <select
        id={id}
        value={value}
        disabled={disabled}
        aria-invalid={error !== undefined || undefined}
        aria-describedby={error === undefined ? undefined : `${id}-error`}
        className={cx(
          "h-10 rounded-control border bg-surface px-3 text-sm text-fg disabled:opacity-50",
          error === undefined ? "border-line" : "border-danger",
          focusRing,
        )}
        onChange={(event) => {
          onChange(event.target.value);
        }}
      >
        {children}
      </select>
      {error !== undefined && (
        <p id={`${id}-error`} className="text-sm font-medium text-danger">
          {error}
        </p>
      )}
    </div>
  );
}
