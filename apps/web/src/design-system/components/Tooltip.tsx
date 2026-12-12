import * as RadixTooltip from "@radix-ui/react-tooltip";
import type { ReactElement, ReactNode } from "react";

export interface TooltipProps {
  content: ReactNode;
  /** One focusable element; the tooltip shows on its hover and keyboard focus. */
  children: ReactElement;
  side?: "top" | "right" | "bottom" | "left";
  defaultOpen?: boolean;
}

/** Supplementary text only: never put the sole name or instructions of a control in a tooltip. */
export function Tooltip({ content, children, side = "top", defaultOpen }: TooltipProps) {
  return (
    <RadixTooltip.Provider delayDuration={300}>
      <RadixTooltip.Root defaultOpen={defaultOpen}>
        <RadixTooltip.Trigger asChild>{children}</RadixTooltip.Trigger>
        <RadixTooltip.Portal>
          <RadixTooltip.Content
            side={side}
            sideOffset={4}
            className="z-50 max-w-xs rounded-control bg-fg px-2 py-1 text-xs text-surface shadow"
          >
            {content}
            <RadixTooltip.Arrow className="fill-fg" />
          </RadixTooltip.Content>
        </RadixTooltip.Portal>
      </RadixTooltip.Root>
    </RadixTooltip.Provider>
  );
}
