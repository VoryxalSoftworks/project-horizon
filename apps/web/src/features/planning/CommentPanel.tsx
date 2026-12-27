import { useEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";

import { SidePanel } from "../../design-system";
import { Failure } from "../../lib/Failure";
import { MoreButton } from "../../lib/MoreButton";
import { useLoad } from "../../lib/useLoad";
import { usePages } from "../../lib/usePages";
import { CommentForm, type Drafts } from "./CommentForm";
import {
  listComments,
  onOf,
  readComment,
  readThread,
  writeComment,
  type Comment,
  type On,
} from "./comments";
import { CommentThread, Said } from "./CommentThread";
import { DeleteDialog } from "./DeleteComment";
import type { Edit } from "./edits";
import { useEditWords } from "./EditLines";
import { commentError } from "./messages";
import { codeOf, patiently } from "./patience";
import type { Levels } from "./view";

/** What the panel is open for: what the comments are on, in words, or one comment, as a notice names it. */
export type Commented =
  { kind: "on"; on: On; words: string; narrowed: boolean } | { kind: "comment"; id: string };

interface Shared {
  planId: string;
  levels: Levels;
  drafts: Drafts;
  canWrite: boolean;
  /** How many comments are on it may have changed, without their replies. */
  onChanged: (on: On) => void;
}

export interface CommentPanelProps extends Shared {
  about: Commented;
  /** The edits of the plan that were read: they say what a comment on one is about. */
  edits: Edit[];
  onClose: () => void;
  onReturnFocus: () => void;
}

/** The comments on a cell, on a row or on an edit, at the side of the plan. It stays on what it was opened for. */
export function CommentPanel({
  about,
  edits,
  onClose,
  onReturnFocus,
  ...shared
}: CommentPanelProps) {
  const intl = useIntl();
  const { planId, levels } = shared;
  const words = useEditWords(levels);
  const [attempt, setAttempt] = useState(0);
  const target = about.kind === "comment" ? about.id : undefined;
  const thread = useLoad(
    () => (target === undefined ? Promise.resolve(undefined) : readThread(planId, target)),
    JSON.stringify([planId, target, attempt]),
  );
  const first = thread.kind === "ready" ? thread.value : undefined;
  const on = about.kind === "on" ? about.on : first && onOf(first);

  let place = about.kind === "on" ? about.words : undefined;
  if (first?.cell != null) place = words.numbers(first.cell);
  if (first?.adjustment_id != null) {
    const edit = edits.find(({ id }) => id === first.adjustment_id);
    place =
      edit === undefined
        ? intl.formatMessage({ id: "planning.comment.onAnEdit" })
        : editPlace(intl.formatMessage, words, edit);
  }
  return (
    <SidePanel
      title={intl.formatMessage({ id: "planning.comment.title" })}
      description={place}
      closeLabel={intl.formatMessage({ id: "common.close" })}
      onClose={onClose}
      onReturnFocus={onReturnFocus}
    >
      {about.kind === "on" && about.narrowed && (
        <p>{intl.formatMessage({ id: "planning.comment.narrowed" })}</p>
      )}
      {about.kind === "comment" && thread.kind === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {thread.kind === "failed" &&
        (thread.code === "comment_not_found" ? (
          <p role="alert">{intl.formatMessage({ id: "planning.comment.gone" })}</p>
        ) : (
          <Failure
            code={thread.code}
            message={commentError}
            onRetry={() => {
              setAttempt((before) => before + 1);
            }}
          />
        ))}
      {on !== undefined && <Comments {...shared} on={on} first={first} target={target} />}
    </SidePanel>
  );
}

/** An edit as the place of a comment, in words. */
export function editPlace(
  format: ReturnType<typeof useIntl>["formatMessage"],
  words: ReturnType<typeof useEditWords>,
  edit: Edit,
): string {
  return format(
    { id: "planning.comment.onEdit" },
    { seq: edit.seq, what: words.what(edit), where: words.numbers(edit) },
  );
}

interface CommentsProps extends Shared {
  on: On;
  /** The thread that a person came for: it goes first. */
  first?: Comment;
  target?: string;
}

function Comments({ on, first, target, onChanged, ...shared }: CommentsProps) {
  const intl = useIntl();
  const { planId, drafts, canWrite } = shared;
  const [attempt, setAttempt] = useState(0);
  /** Written here: the pages read before do not have them. */
  const [mine, setMine] = useState<Comment[]>([]);
  /** The comment that is to be deleted, once a person confirms it, and the button that asked. */
  const [asking, setAsking] = useState<{ comment: Comment; button: HTMLElement }>();
  /** The threads that something was deleted from, as they are since: null for one that is gone. */
  const [since, setSince] = useState<ReadonlyMap<string, Comment | null>>(new Map());
  /** The replies that were deleted. */
  const [gone, setGone] = useState<ReadonlySet<string>>(new Set());
  /** The list was read again after a deletion: it says what is left, also of `first`. */
  const [isAfresh, setAfresh] = useState(false);
  const wanted = useRef(true);
  useEffect(() => {
    wanted.current = true;
    return () => {
      wanted.current = false;
    };
  }, []);
  const name = JSON.stringify(on);
  const pages = usePages(
    (cursor) =>
      patiently(
        () => listComments(planId, on, cursor),
        () => wanted.current,
      ),
    JSON.stringify([name, attempt]),
  );
  const read = new Set(pages.items.map(({ id }) => id));
  const top = isAfresh ? undefined : first;
  const others = [...mine.filter(({ id }) => !read.has(id)), ...pages.items].filter(
    ({ id }) => id !== top?.id,
  );
  const shown = (top === undefined ? others : [top, ...others]).flatMap((one) => {
    const now = since.get(one.id);
    return now === null ? [] : [now ?? one];
  });

  /** Shows what is left of its thread, as the API has it: the place of a comment stays while something replies to it. */
  const settle = async (deleted: Comment) => {
    const root = deleted.reply_to ?? deleted.id;
    const left = await readComment(planId, root).catch((error: unknown) =>
      codeOf(error) === "comment_not_found" ? null : undefined,
    );
    if (left === undefined) {
      setMine([]);
      setSince(new Map());
      setAfresh(true);
      setAttempt((before) => before + 1);
    } else {
      setSince((before) => new Map(before).set(root, left));
    }
    if (deleted.reply_to !== null) setGone((before) => new Set(before).add(deleted.id));
    onChanged(on);
    setAsking(undefined);
  };
  return (
    <>
      {canWrite && (
        <CommentForm
          planId={planId}
          drafts={drafts}
          name={name}
          label={intl.formatMessage({ id: "planning.comment.yours" })}
          action={intl.formatMessage({ id: "planning.comment.send" })}
          takesFocus={target === undefined}
          onSend={async (written, key) => {
            const id = await writeComment(planId, on, written, key);
            onChanged(on);
            await readComment(planId, id).then(
              (made) => {
                setMine((before) => [made, ...before]);
              },
              () => {
                setAttempt((before) => before + 1); // it is there: the first page has it
              },
            );
          }}
        />
      )}
      {pages.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {pages.state === "failed" && (
        <Failure
          code={pages.code ?? "unexpected"}
          message={commentError}
          onRetry={() => {
            setAttempt((before) => before + 1);
          }}
        />
      )}
      {pages.state === "ready" && shown.length === 0 && (
        <p className="text-fg-muted">{intl.formatMessage({ id: "planning.comment.none" })}</p>
      )}
      {shown.length > 0 && (
        <ul
          aria-label={intl.formatMessage({ id: "planning.comment.title" })}
          className="flex flex-col gap-3"
        >
          {shown.map((one) => (
            <CommentThread
              key={one.id}
              {...shared}
              comment={one}
              target={one.id === first?.id ? target : undefined}
              gone={gone}
              onDelete={(comment, button) => {
                setAsking({ comment, button });
              }}
            />
          ))}
        </ul>
      )}
      <MoreButton pages={pages} message={commentError} />
      {asking !== undefined && (
        <DeleteDialog
          planId={planId}
          comment={asking.comment}
          onDeleted={() => settle(asking.comment)}
          onClose={() => {
            setAsking(undefined);
          }}
          onReturnFocus={() => {
            asking.button.focus();
          }}
        >
          <Said comment={asking.comment} />
        </DeleteDialog>
      )}
    </>
  );
}
