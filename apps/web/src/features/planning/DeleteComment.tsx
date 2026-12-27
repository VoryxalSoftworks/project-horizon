/** To delete a comment: who is offered it, and the dialog that asks first. */
import { useRef, useState, type ReactNode } from "react";
import { useIntl } from "react-intl";

import { useAccount, useCan } from "../../auth/AuthProvider";
import { Button, Dialog } from "../../design-system";
import { deleteComment, type Comment } from "./comments";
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

export interface DeleteDialogProps {
  planId: string;
  comment: Comment;
  /** It was deleted: what is left is shown once this is done. */
  onDeleted: () => Promise<void>;
  onClose: () => void;
  onReturnFocus: () => void;
  /** The comment, to read before it goes. */
  children: ReactNode;
}

/** Asks first: there is no undo. */
export function DeleteDialog({
  planId,
  comment,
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
      setCode(codeOf(error));
      setSending(false);
      return;
    }
    await onDeleted();
  };
  const close = () => {
    if (!sending) onClose();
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
        onOpenChange={close}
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
            <Button ref={cancel} variant="secondary" aria-disabled={sending} onClick={close}>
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
