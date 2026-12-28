import * as RadixDialog from "@radix-ui/react-dialog";
import type { ReactNode, RefObject } from "react";

import { cx, focusRing } from "../cx";

export interface DialogProps {
  /** The element that opens the dialog, usually a Button. Without one, the screen opens it with `open`. */
  trigger?: ReactNode;
  /** What takes the focus as the dialog opens; without it, the close button does. */
  initialFocus?: RefObject<HTMLElement | null>;
  /** Gives the focus back when the dialog closes, where no trigger can take it. */
  onReturnFocus?: () => void;
  title: string;
  description?: string;
  /** Accessible name of the close button. */
  closeLabel: string;
  children?: ReactNode;
  open?: boolean;
  defaultOpen?: boolean;
  onOpenChange?: (open: boolean) => void;
}

/** A modal dialog: focus moves in, stays in, and returns to the trigger on close (Radix). It is over a `SidePanel`. */
export function Dialog({
  trigger,
  initialFocus,
  onReturnFocus,
  title,
  description,
  closeLabel,
  children,
  ...root
}: DialogProps) {
  return (
    <RadixDialog.Root {...root}>
      {trigger !== undefined && <RadixDialog.Trigger asChild>{trigger}</RadixDialog.Trigger>}
      <RadixDialog.Portal>
        <RadixDialog.Overlay className="fixed inset-0 z-40 bg-overlay" />
        <RadixDialog.Content
          className={cx(
            "fixed top-1/2 left-1/2 z-40 w-[min(32rem,calc(100vw-2rem))] -translate-x-1/2 -translate-y-1/2",
            "max-h-[calc(100vh-2rem)] overflow-auto",
            "rounded-card border border-line-subtle bg-surface p-6 text-fg shadow-lg",
            "focus:outline-none",
          )}
          onOpenAutoFocus={(event) => {
            if (initialFocus?.current == null) return;
            event.preventDefault();
            initialFocus.current.focus();
          }}
          onCloseAutoFocus={(event) => {
            if (onReturnFocus === undefined) return;
            event.preventDefault();
            onReturnFocus();
          }}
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
