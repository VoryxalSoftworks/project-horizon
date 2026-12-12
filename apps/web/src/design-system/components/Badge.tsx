import type { ComponentProps } from "react";

import { cx } from "../cx";

export type BadgeTone = "neutral" | "accent" | "success" | "warning" | "danger";

export interface BadgeProps extends ComponentProps<"span"> {
  /** Colour only reinforces the label: the text must say the status on its own. */
  tone?: BadgeTone;
}

const tones: Record<BadgeTone, string> = {
  neutral: "text-fg-muted",
  accent: "text-accent",
  success: "text-success",
  warning: "text-warning",
  danger: "text-danger",
};

export function Badge({ tone = "neutral", className, ...props }: BadgeProps) {
  return (
    <span
      className={cx(
        "inline-flex items-center rounded-full border border-current bg-surface-raised px-2 py-0.5",
        "text-xs font-medium",
        tones[tone],
        className,
      )}
      {...props}
    />
  );
}
