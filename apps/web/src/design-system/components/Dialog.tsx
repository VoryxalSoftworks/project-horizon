import * as RadixDialog from "@radix-ui/react-dialog";
import type { ReactNode } from "react";

import { cx, focusRing } from "../cx";

export interface DialogProps {
  /** The element that opens the dialog, usually a Button. */
  trigger: ReactNode;
  title: string;
  description?: string;
  /** Accessible name of the close button. */
  closeLabel: string;
  children?: ReactNode;
  open?: boolean;
  defaultOpen?: boolean;
  onOpenChange?: (open: boolean) => void;
}

/** A modal dialog: focus moves in, stays in, and returns to the trigger on close (Radix). */
export function Dialog({
  trigger,
  title,
  description,
  closeLabel,
  children,
  ...root
}: DialogProps) {
  return (
    <RadixDialog.Root {...root}>
      <RadixDialog.Trigger asChild>{trigger}</RadixDialog.Trigger>
      <RadixDialog.Portal>
        <RadixDialog.Overlay className="fixed inset-0 bg-overlay" />
        <RadixDialog.Content
          className={cx(
            "fixed top-1/2 left-1/2 w-[min(32rem,calc(100vw-2rem))] -translate-x-1/2 -translate-y-1/2",
            "rounded-card border border-line-subtle bg-surface p-6 text-fg shadow-lg",
            "focus:outline-none",
          )}
          // Without a description, say so explicitly: Radix otherwise points aria-describedby at nothing.
          {...(description === undefined ? { "aria-describedby": undefined } : {})}
        >
          <div className="flex items-start justify-between gap-4">
            <RadixDialog.Title className="text-lg font-semibold">{title}</RadixDialog.Title>
            <RadixDialog.Close
              aria-label={closeLabel}
              className={cx(
                "-m-1 inline-flex size-8 items-center justify-center rounded-control text-fg-muted",
                "hover:bg-surface-raised hover:text-fg",
                focusRing,
              )}
            >
              <span aria-hidden="true">✕</span>
            </RadixDialog.Close>
          </div>
          {description !== undefined && (
            <RadixDialog.Description className="mt-1 text-sm text-fg-muted">
              {description}
            </RadixDialog.Description>
          )}
          {children !== undefined && <div className="mt-4 text-sm">{children}</div>}
        </RadixDialog.Content>
      </RadixDialog.Portal>
    </RadixDialog.Root>
  );
}
