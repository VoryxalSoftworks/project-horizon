import { cx, focusRing } from "../cx";

export type ThemeChoice = "light" | "dark" | "system";

export interface ThemeToggleProps {
  value: ThemeChoice;
  onValueChange: (value: ThemeChoice) => void;
  /** The group's accessible name and each option's label. */
  labels: { label: string } & Record<ThemeChoice, string>;
}

const choices: ThemeChoice[] = ["light", "dark", "system"];

/** Light, dark or follow the system: three toggle buttons, the current one pressed. */
export function ThemeToggle({ value, onValueChange, labels }: ThemeToggleProps) {
  return (
    <div
      role="group"
      aria-label={labels.label}
      className="inline-flex rounded-control border border-line bg-surface p-0.5"
    >
      {choices.map((choice) => (
        <button
          key={choice}
          type="button"
          aria-pressed={value === choice}
          onClick={() => {
            onValueChange(choice);
          }}
          className={cx(
            "rounded-[calc(var(--radius-control)-2px)] px-2.5 py-1 text-xs font-medium",
            value === choice ? "bg-accent text-on-accent" : "text-fg-muted hover:text-fg",
            focusRing,
          )}
        >
          {labels[choice]}
        </button>
      ))}
    </div>
  );
}
