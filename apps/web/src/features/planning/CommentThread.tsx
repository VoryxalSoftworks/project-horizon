import { useEffect, useId, useRef, useState, type ReactNode, type RefObject } from "react";
import { useIntl } from "react-intl";

import { useAccount } from "../../auth/AuthProvider";
import { Button, cx, focusRing } from "../../design-system";
import { Failure } from "../../lib/Failure";
import { MoreButton } from "../../lib/MoreButton";
import { usePages } from "../../lib/usePages";
import { CommentForm, type Drafts } from "./CommentForm";
import { listReplies, readComment, writeComment, type Comment, type Person } from "./comments";
import { DeleteButton, type OnDelete } from "./DeleteComment";
import { useEditWords } from "./EditLines";
import { partsOf } from "./mentions";
import { commentError } from "./messages";
import type { Levels } from "./view";

export interface CommentThreadProps {
  planId: string;
  comment: Comment;
  levels: Levels;
  drafts: Drafts;
  canWrite: boolean;
  /** The comment, or the reply to it, that a person came for: it takes the focus. */
  target?: string;
  /** The replies that were deleted here: the pages read before still have them. */
  gone: ReadonlySet<string>;
  /** Asks whether to delete the comment, or a reply to it. */
  onDelete: OnDelete;
}

/** A comment with its replies, which are read when they are opened. */
export function CommentThread({
  planId,
  comment,
  levels,
  drafts,
  canWrite,
  target,
  gone,
  onDelete,
}: CommentThreadProps) {
  const intl = useIntl();
  const words = useEditWords(levels);
  const replyName = `reply ${comment.id}`;
  const [isOpen, setOpen] = useState(target !== undefined && comment.replies > 0);
  const [isReplying, setReplying] = useState(canWrite && drafts.has(replyName));
  /** The form was opened by its button, not with the panel. */
  const [asked, setAsked] = useState(false);
  /** Written here: the pages read before do not have them. */
  const [mine, setMine] = useState<Comment[]>([]);
  const [attempt, setAttempt] = useState(0);
  const reply = useRef<HTMLButtonElement>(null);
  const repliesId = useId();
  /** The comment as it was last read, which counts the replies written here until then. */
  const [known, setKnown] = useState({ comment, written: 0 });
  if (known.comment !== comment) {
    setKnown({ comment, written: mine.length });
    if (comment.replies === 0) setOpen(false);
  }
  const count = comment.replies + mine.length - known.written;
  /** The target had the focus: it does not take it again when the replies are closed and opened. */
  const arrivedRef = useRef(false);
  const canReply = canWrite && comment.text !== null;
  return (
    <li className="flex flex-col gap-2 border-t border-line-subtle pt-3">
      <Said comment={comment} isTarget={target === comment.id} arrivedRef={arrivedRef}>
        {comment.cell !== null && (
          <p className="text-xs text-fg-muted">{words.periods(comment.cell)}</p>
        )}
      </Said>
      <div className="flex flex-wrap gap-2">
        {count > 0 && (
          <Button
            size="sm"
            variant="ghost"
            aria-expanded={isOpen}
            aria-controls={isOpen ? repliesId : undefined}
            onClick={() => {
              setOpen(!isOpen);
            }}
          >
            {intl.formatMessage({ id: "planning.comment.replies" }, { count })}
          </Button>
        )}
        {canReply && !isReplying && (
          <Button
            ref={reply}
            size="sm"
            variant="ghost"
            onClick={() => {
              setAsked(true);
              setReplying(true);
            }}
          >
            {intl.formatMessage({ id: "planning.comment.reply" })}
          </Button>
        )}
        <DeleteButton comment={comment} onDelete={onDelete} />
      </div>
      {isOpen && (
        <div id={repliesId} className="ml-3 border-l-2 border-line-subtle pl-3">
          <Replies
            key={attempt}
            planId={planId}
            id={comment.id}
            mine={mine}
            gone={gone}
            onDelete={onDelete}
            target={target}
            arrivedRef={arrivedRef}
            onRetry={() => {
              setAttempt((before) => before + 1);
            }}
          />
        </div>
      )}
      {canReply && isReplying && (
        <CommentForm
          planId={planId}
          drafts={drafts}
          name={replyName}
          label={intl.formatMessage({ id: "planning.comment.yourReply" })}
          action={intl.formatMessage({ id: "planning.comment.sendReply" })}
          takesFocus={asked}
          onSend={async (written, key) => {
            const id = await writeComment(planId, { reply_to: comment.id }, written, key);
            setOpen(true);
            await readComment(planId, id).then(
              (made) => {
                setMine((before) => [...before, made]);
              },
              () => {
                setAttempt((before) => before + 1); // it is there: the list may have it
              },
            );
          }}
          onCancel={() => {
            setReplying(false);
            requestAnimationFrame(() => reply.current?.focus());
          }}
        />
      )}
    </li>
  );
}

interface RepliesProps extends Pick<CommentThreadProps, "gone" | "onDelete"> {
  planId: string;
  id: string;
  mine: Comment[];
  target?: string;
  arrivedRef: RefObject<boolean>;
  onRetry: () => void;
}

function Replies({ planId, id, mine, target, arrivedRef, gone, onDelete, onRetry }: RepliesProps) {
  const intl = useIntl();
  const pages = usePages((cursor) => listReplies(planId, id, cursor), id);
  const read = new Set(pages.items.map((one) => one.id));
  const shown = [...pages.items, ...mine.filter((one) => !read.has(one.id))].filter(
    (one) => !gone.has(one.id),
  );
  // A reply further down than the first page: the next ones are read until it is here.
  const { more } = pages;
  const isMissing = target !== undefined && target !== id && !read.has(target) && !gone.has(target);
  useEffect(() => {
    if (isMissing && pages.code === undefined) more?.();
  }, [isMissing, more, pages.code]);
  return (
    <>
      {pages.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {pages.state === "failed" && (
        <Failure code={pages.code ?? "unexpected"} message={commentError} onRetry={onRetry} />
      )}
      <ul className="flex flex-col gap-3">
        {shown.map((one) => (
          <li key={one.id} className="flex flex-col items-start gap-1">
            <Said comment={one} isTarget={target === one.id} arrivedRef={arrivedRef} />
            <DeleteButton comment={one} onDelete={onDelete} />
          </li>
        ))}
      </ul>
      {(more !== undefined || pages.loadingMore) && (
        <MoreButton
          pages={{ ...pages, items: pages.items.filter((one) => !gone.has(one.id)) }}
          message={commentError}
        />
      )}
    </>
  );
}

interface SaidProps {
  comment: Comment;
  /** What a person came for: it takes the focus, once. */
  isTarget?: boolean;
  arrivedRef?: RefObject<boolean>;
  children?: ReactNode;
}

/** Who wrote a comment, when, and what. */
export function Said({ comment, isTarget = false, arrivedRef, children }: SaidProps) {
  const intl = useIntl();
  const { me } = useAccount();
  const box = useRef<HTMLElement>(null);
  useEffect(() => {
    if (!isTarget || arrivedRef === undefined || arrivedRef.current) return;
    arrivedRef.current = true;
    box.current?.focus({ preventScroll: true });
    box.current?.scrollIntoView({ block: "center" });
  }, [isTarget, arrivedRef]);
  const nameOf = (person: Person) =>
    person.email ?? intl.formatMessage({ id: "planning.edits.other" });
  const { author, text } = comment;
  const who =
    author.user_id === me.user_id
      ? intl.formatMessage({ id: "planning.edits.you" })
      : nameOf(author);
  const when = intl.formatDate(comment.created_at, { dateStyle: "short", timeStyle: "short" });
  return (
    <article
      ref={box}
      tabIndex={-1}
      aria-label={intl.formatMessage({ id: "planning.comment.by" }, { who, when })}
      className={cx(
        "flex w-full flex-col gap-1 rounded-control",
        isTarget && "bg-surface-raised p-2",
        focusRing,
      )}
    >
      <p className="flex flex-wrap justify-between gap-x-3">
        <span
          className={cx("font-medium break-all", !who.includes("@") && "first-letter:uppercase")}
        >
          {who}
        </span>
        <time dateTime={comment.created_at} className="text-fg-muted">
          {when}
        </time>
      </p>
      {children}
      {text === null ? (
        <p className="text-fg-muted italic">
          {intl.formatMessage({ id: "planning.comment.deleted" })}
        </p>
      ) : (
        <p className="break-words whitespace-pre-wrap">
          {partsOf(text, comment.mentions).map((part, place) =>
            "words" in part ? (
              part.words
            ) : (
              <strong key={place} className="font-medium text-accent">
                @
                {part.person === null
                  ? intl.formatMessage({ id: "planning.comment.nobody" })
                  : nameOf(part.person)}
              </strong>
            ),
          )}
        </p>
      )}
    </article>
  );
}
