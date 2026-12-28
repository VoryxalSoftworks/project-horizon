/** To delete a comment: who is offered it, and the dialog that asks first. */
import { useRef, useState, type ReactNode } from "react";
import { useIntl } from "react-intl";
import { Button, Dialog } from "@horizon/web-kit/design-system";

import { useAccount, useCan } from "../../auth/AuthProvider";
import { deleteComment, readComment, type Comment } from "./comments";
import { maybeMade } from "./edits";
import { deleteError } from "./messages";
import { codeOf } from "./patience";

export type OnDelete = (comment: Comment, button: HTMLElement) => void;

interface DeleteButtonProps {
  comment: Comment;
  /** Asks whether to delete it. */
  onDelete: OnDelete;
}

/** Offered to the author, and to a tenant admin. The API decides in any case. */
export function DeleteButton({ comment, onDelete }: DeleteButtonProps) {
  const intl = useIntl();
  const { me } = useAccount();
  const can = useCan();
  const isAllowed = comment.author.user_id === me.user_id || can("users.manage");
  if (comment.text === null || !isAllowed) return null;
  return (
    <Button
      size="sm"
      variant="ghost"
      onClick={(event) => {
        onDelete(comment, event.currentTarget);
      }}
    >
      {intl.formatMessage({ id: "planning.comment.delete" })}
    </Button>
  );
}

/** What to give the focus to once a comment has gone, the best first: its own place, the next one, the one before, and
 * for a reply its thread. Asked for before it goes, and then the first that is still on screen is the one. */
export function placesAround(inside: Element): HTMLElement[] {
  const item = inside.closest("li");
  if (item === null) return [];
  const own = [item, item.nextElementSibling, item.previousElementSibling].flatMap(
    (one) => one?.querySelector("article") ?? [],
  );
  const above = item.parentElement;
  return above === null ? own : [...own, ...placesAround(above)];
}

export interface DeleteDialogProps {
  planId: string;
  comment: Comment;
  /** The answer of an earlier try was lost, also in a dialog closed since: it may be deleted already. */
  isLost: boolean;
  onLost: () => void;
  /** It is deleted, here or by somebody else before: what is left is shown once this is done. */
  onDeleted: (by: "here" | "other") => Promise<void>;
  onClose: () => void;
  onReturnFocus: () => void;
  /** The comment, to read before it goes. */
  children: ReactNode;
}

/** Asks first: there is no undo. */
export function DeleteDialog({
  planId,
  comment,
  isLost,
  onLost,
  onDeleted,
  onClose,
  onReturnFocus,
  children,
}: DeleteDialogProps) {
  const intl = useIntl();
  const [sending, setSending] = useState(false);
  const [code, setCode] = useState<string>();
  const cancel = useRef<HTMLButtonElement>(null);
  const isReply = comment.reply_to !== null;

  const send = async () => {
    setSending(true);
    setCode(undefined);
    try {
      await deleteComment(planId, comment.id);
    } catch (error) {
      const refused = codeOf(error);
      if (refused === "comment_not_found") {
        await onDeleted(isLost ? "here" : "other");
        return;
      }
      setCode(refused);
      if (maybeMade(refused)) onLost();
      setSending(false);
      return;
    }
    await onDeleted("here");
  };
  const close = async () => {
    if (sending) return;
    if (isLost) {
      // The panel must not go on showing what the lost request deleted.
      setSending(true);
      const isThere = await readComment(planId, comment.id).then(
        ({ text }) => text !== null,
        (error: unknown) => codeOf(error) !== "comment_not_found",
      );
      if (!isThere) {
        await onDeleted("here");
        return;
      }
    }
    onClose();
  };

  return (
    // The keys pressed in the dialog go up to the panel too, which Esc would close.
    <div
      role="presentation"
      className="contents"
      onKeyDown={(event) => {
        event.stopPropagation();
      }}
    >
      <Dialog
        open
        title={intl.formatMessage({
          id: isReply ? "planning.comment.delete.askReply" : "planning.comment.delete.ask",
        })}
        description={intl.formatMessage({ id: "planning.comment.delete.forGood" })}
        closeLabel={intl.formatMessage({ id: "common.close" })}
        initialFocus={cancel}
        onReturnFocus={onReturnFocus}
        onOpenChange={() => void close()}
      >
        <div className="flex flex-col gap-4">
          <div
            role="group"
            // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- a long text scrolls by keyboard
            tabIndex={0}
            aria-label={intl.formatMessage({ id: "planning.comment.delete.what" })}
            className="max-h-40 overflow-y-auto rounded-control bg-surface-raised p-3"
          >
            {children}
          </div>
          {comment.replies > 0 && (
            <p>{intl.formatMessage({ id: "planning.comment.delete.repliesStay" })}</p>
          )}
          {code !== undefined && (
            <p role="alert" className="font-medium text-danger">
              {intl.formatMessage({ id: deleteError(code) })}
            </p>
          )}
          <div className="flex flex-wrap gap-3">
            <Button
              ref={cancel}
              variant="secondary"
              aria-disabled={sending}
              onClick={() => void close()}
            >
              {intl.formatMessage({ id: "planning.comment.delete.cancel" })}
            </Button>
            <Button
              variant="danger"
              aria-disabled={sending}
              onClick={() => {
                if (!sending) void send();
              }}
            >
              {intl.formatMessage({ id: "planning.comment.delete" })}
            </Button>
          </div>
        </div>
      </Dialog>
    </div>
  );
}
