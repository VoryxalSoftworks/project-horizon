import * as RadixDialog from "@radix-ui/react-dialog";
import { useRef, type ReactNode } from "react";

import { cx, focusRing } from "../cx";

export interface SidePanelProps {
  title: string;
  /** What it is about, under the title. */
  description?: string;
  /** Accessible name of the close button. */
  closeLabel: string;
  onClose: () => void;
  /** Gives the focus back when the panel closes. */
  onReturnFocus: () => void;
  children?: ReactNode;
}

/** A panel at the right edge that is not modal: the page beside it stays in use, and a click there does not close it.
 * On a narrow screen it covers the page. It takes the focus as it opens. Esc closes it only from inside; what is inside
 * and has its own use for Esc stops the event. */
export function SidePanel({
  title,
  description,
  closeLabel,
  onClose,
  onReturnFocus,
  children,
}: SidePanelProps) {
  const panel = useRef<HTMLDivElement>(null);
  return (
    <RadixDialog.Root
      open
      modal={false}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <RadixDialog.Portal>
        <RadixDialog.Content
          ref={panel}
          className={cx(
            "fixed inset-y-0 right-0 z-30 flex w-full flex-col gap-4 overflow-y-auto p-5 md:w-96",
            "border-l border-line bg-surface text-sm text-fg shadow-lg focus:outline-none",
          )}
          onOpenAutoFocus={(event) => {
            event.preventDefault();
            // What is inside may have taken it as it came.
            if (panel.current?.contains(document.activeElement) !== true) panel.current?.focus();
          }}
          onCloseAutoFocus={(event) => {
            event.preventDefault();
            onReturnFocus();
          }}
          onInteractOutside={(event) => {
            event.preventDefault();
          }}
          // Radix would close it wherever the focus is, before what is inside hears the key.
          onEscapeKeyDown={(event) => {
            event.preventDefault();
          }}
          onKeyDown={(event) => {
            if (event.key === "Escape") onClose();
          }}
          {...(description === undefined ? { "aria-describedby": undefined } : {})}
        >
          <div className="flex items-start justify-between gap-4">
            <RadixDialog.Title className="text-lg font-semibold">{title}</RadixDialog.Title>
            <RadixDialog.Close
              aria-label={closeLabel}
              className={cx(
                "-m-1 inline-flex size-8 shrink-0 items-center justify-center rounded-control",
                "text-fg-muted hover:bg-surface-raised hover:text-fg",
                focusRing,
              )}
            >
              <span aria-hidden="true">✕</span>
            </RadixDialog.Close>
          </div>
          {description !== undefined && (
            <RadixDialog.Description className="-mt-2 break-words text-fg-muted">
              {description}
            </RadixDialog.Description>
          )}
          {children}
        </RadixDialog.Content>
      </RadixDialog.Portal>
    </RadixDialog.Root>
  );
}
