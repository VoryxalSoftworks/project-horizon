import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import { useIntl } from "react-intl";

import { Button, cx, focusRing } from "../../design-system";
import { findPeople } from "./comments";
import { maybeMade } from "./edits";
import {
  hasEmail,
  MAX_LENGTH,
  MAX_MENTIONS,
  typedAt,
  wrongWith,
  written,
  type Mentioned,
  type Written,
  type Wrong,
} from "./mentions";
import { commentError } from "./messages";
import { codeOf } from "./patience";

/** How long a start of an address waits for its next letter before it is looked for. */
export const TYPING_MS = 300;

/** What was typed and not sent. */
export interface Draft {
  text: string;
  /** Those chosen from the list, also the ones whose address was erased since. */
  people: Mentioned[];
  /** The last request: these words, sent again, have its key, also from a panel that was closed in between. */
  request?: { words: string; key: string };
}

/** What was typed on this page, by what it is on: it stays while the panel is closed. */
export type Drafts = Map<string, Draft>;

export interface CommentFormProps {
  planId: string;
  drafts: Drafts;
  /** What it is on, in `drafts`. */
  name: string;
  label: string;
  action: string;
  /** It was opened by a button: it takes the focus. */
  takesFocus?: boolean;
  /** Sends it. The same words have the same key, so that they are one comment. */
  onSend: (words: Written, key: string) => Promise<void>;
  onCancel?: () => void;
}

type Found =
  { start: string; state: "ready"; people: Mentioned[] } | { start: string; state: "failed" };

/** The field of a comment or a reply, with the people to mention under it. */
export function CommentForm({
  planId,
  drafts,
  name,
  label,
  action,
  takesFocus = false,
  onSend,
  onCancel,
}: CommentFormProps) {
  const intl = useIntl();
  const id = useId();
  const field = useRef<HTMLTextAreaElement>(null);
  const [draft, setDraft] = useState<Draft>(() => drafts.get(name) ?? { text: "", people: [] });
  const [caret, setCaret] = useState(0);
  const [wrong, setWrong] = useState<Wrong>();
  const [code, setCode] = useState<string>();
  const [sending, setSending] = useState(false);
  const [sent, setSent] = useState(false);
  useEffect(() => {
    if (takesFocus) field.current?.focus();
  }, [takesFocus]);

  const keep = (next: Draft) => {
    setDraft(next);
    if (next.text === "") drafts.delete(name);
    else drafts.set(name, next);
  };

  const typed = typedAt(draft.text, caret);
  /** An address that was chosen before is not looked for again when the caret comes back to it. */
  const isChosen = draft.people.some(({ email }) => email === typed?.start);
  const start = isChosen ? undefined : typed?.start;
  const [found, setFound] = useState<Found>();
  /** The "@" whose list was closed, or whose person was chosen. */
  const [closedAt, setClosedAt] = useState<number>();
  const [choice, setChoice] = useState(0);
  useEffect(() => {
    if (start === undefined) return;
    let current = true;
    const timer = setTimeout(() => {
      findPeople(planId, start).then(
        (people) => {
          if (!current) return;
          setFound({ start, state: "ready", people: people.filter(hasEmail) });
          setChoice(0);
        },
        () => {
          if (current) setFound({ start, state: "failed" });
        },
      );
    }, TYPING_MS);
    return () => {
      current = false;
      clearTimeout(timer);
    };
  }, [planId, start]);
  const asks = start !== undefined && typed?.from !== closedAt;
  const answer = asks && found?.start === start ? found : undefined;
  const people = answer?.state === "ready" ? answer.people : [];
  const active = Math.min(choice, people.length - 1);

  const choose = (person: Mentioned) => {
    if (typed === undefined) return;
    const before = `${draft.text.slice(0, typed.from)}@${person.email} `;
    const after = draft.text.slice(caret).replace(/^ /, "");
    const others = draft.people.filter((one) => one.user_id !== person.user_id);
    keep({ ...draft, text: before + after, people: [...others, person] });
    setClosedAt(typed.from);
    setCaret(before.length);
    // After the text is in the field, which would put the caret at its end.
    requestAnimationFrame(() => {
      field.current?.focus();
      field.current?.setSelectionRange(before.length, before.length);
    });
  };

  const send = () => {
    if (sending) return;
    const words = written(draft.text, draft.people);
    const why = wrongWith(draft.text, words);
    setWrong(why);
    setCode(undefined);
    setSent(false);
    if (why !== undefined) {
      field.current?.focus();
      return;
    }
    const same = JSON.stringify(words);
    const request =
      draft.request?.words === same ? draft.request : { words: same, key: crypto.randomUUID() };
    keep({ ...draft, request });
    setSending(true);
    onSend(words, request.key)
      .then(
        () => {
          // The panel can have been closed and opened since, and something else typed there.
          if (
            drafts.get(name)?.request?.key === request.key &&
            drafts.get(name)?.text === draft.text
          )
            drafts.delete(name);
          setDraft({ text: "", people: [] });
          setSent(true);
          field.current?.focus();
        },
        (error: unknown) => {
          setCode(codeOf(error));
        },
      )
      .finally(() => {
        setSending(false);
      });
  };

  const onKeyDown = (event: KeyboardEvent) => {
    if (event.nativeEvent.isComposing) return;
    const person = people[active];
    const keys: Record<string, (() => void) | undefined> =
      event.key === "Enter" && (event.ctrlKey || event.metaKey)
        ? { Enter: send }
        : answer === undefined
          ? {}
          : {
              Escape: () => {
                setClosedAt(typed?.from);
              },
              ...(person === undefined || event.shiftKey
                ? {}
                : {
                    ArrowDown: () => {
                      setChoice((active + 1) % people.length);
                    },
                    ArrowUp: () => {
                      setChoice((active + people.length - 1) % people.length);
                    },
                    Enter: () => {
                      choose(person);
                    },
                    Tab: () => {
                      choose(person);
                    },
                  }),
            };
    const act = keys[event.key];
    if (act === undefined) return;
    event.preventDefault();
    event.stopPropagation(); // Esc closes the list alone, not the panel
    act();
  };

  const listId = `${id}-people`;
  const optionId = (place: number) => `${listId}-${String(place)}`;
  const errorId = `${id}-error`;
  const hintId = `${id}-hint`;
  const error =
    wrong === undefined
      ? undefined
      : intl.formatMessage(
          { id: `planning.comment.wrong.${wrong}` },
          { most: wrong === "long" ? MAX_LENGTH : MAX_MENTIONS },
        );
  return (
    <form
      noValidate
      aria-label={label}
      className="flex flex-col gap-2"
      onSubmit={(event) => {
        event.preventDefault();
        send();
      }}
    >
      <label htmlFor={id} className="font-medium">
        {label}
      </label>
      <textarea
        ref={field}
        id={id}
        rows={3}
        value={draft.text}
        readOnly={sending}
        aria-invalid={error !== undefined || undefined}
        aria-describedby={cx(error !== undefined && errorId, hintId)}
        aria-autocomplete="list"
        aria-controls={people.length > 0 ? listId : undefined}
        aria-activedescendant={people.length > 0 ? optionId(active) : undefined}
        className={cx(
          "rounded-control border bg-surface px-3 py-2 text-fg",
          error === undefined ? "border-line" : "border-danger",
          focusRing,
        )}
        onChange={(event) => {
          keep({ ...draft, text: event.target.value });
          setCaret(event.target.selectionStart);
          setClosedAt(undefined);
          setWrong(undefined);
          setCode(undefined);
          setSent(false);
        }}
        onSelect={(event) => {
          setCaret(event.currentTarget.selectionStart);
        }}
        onKeyDown={onKeyDown}
      />
      {people.length > 0 && (
        <ul
          id={listId}
          role="listbox"
          aria-label={intl.formatMessage({ id: "planning.comment.people" })}
          className="rounded-control border border-line bg-surface py-1"
        >
          {people.map((person, place) => (
            // The keys are the field's, which keeps the focus.
            // eslint-disable-next-line jsx-a11y/click-events-have-key-events
            <li
              key={person.user_id}
              id={optionId(place)}
              role="option"
              aria-selected={place === active}
              className={cx(
                "cursor-pointer truncate px-3 py-1.5",
                place === active && "bg-accent text-on-accent",
              )}
              onMouseDown={(event) => {
                event.preventDefault(); // the field keeps the focus
              }}
              onClick={() => {
                choose(person);
              }}
            >
              {person.email}
            </li>
          ))}
        </ul>
      )}
      <p role="status" className="text-fg-muted empty:sr-only">
        {sent
          ? intl.formatMessage({ id: "planning.comment.sent" })
          : answer?.state === "failed"
            ? intl.formatMessage({ id: "planning.comment.peopleFailed" })
            : answer !== undefined &&
              intl.formatMessage({ id: "planning.comment.found" }, { count: people.length })}
      </p>
      {error !== undefined && (
        <p id={errorId} role="alert" className="font-medium text-danger">
          {error}
        </p>
      )}
      {code !== undefined && (
        <p role="alert" className="font-medium text-danger">
          {intl.formatMessage({
            id: maybeMade(code) ? "planning.comment.unknown" : commentError(code),
          })}
        </p>
      )}
      <p id={hintId} className="text-xs text-fg-muted">
        {intl.formatMessage({ id: "planning.comment.how" })}
      </p>
      <div className="flex flex-wrap gap-2">
        <Button type="submit" size="sm" aria-disabled={sending} aria-keyshortcuts="Control+Enter">
          {action}
        </Button>
        {onCancel !== undefined && (
          <Button size="sm" variant="secondary" disabled={sending} onClick={onCancel}>
            {intl.formatMessage({ id: "planning.comment.cancelReply" })}
          </Button>
        )}
      </div>
    </form>
  );
}
