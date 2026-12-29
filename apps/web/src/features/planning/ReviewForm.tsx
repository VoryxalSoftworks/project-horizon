import { useId, useRef, useState, type KeyboardEvent } from "react";
import { useIntl } from "react-intl";
import { ActionForm } from "@horizon/web-kit/lib";
import { Button, TextField } from "@horizon/web-kit/design-system";

import {
  deadlineOf,
  fieldOf,
  MAX_OWNERS,
  sameOwners,
  setReview,
  type DemandReview,
  type Reviewed,
} from "./reviews";
import { MIN_SEARCH, type Mentioned } from "./mentions";
import { reviewError } from "./messages";
import { codeOf } from "./patience";
import { optionId, PeopleList, useFoundPeople } from "./PeopleList";

export interface ReviewFormProps {
  planId: string;
  label: string;
  /** The review that it changes; null for a plan that has none. */
  from: DemandReview | null;
  onSet: (answer: Reviewed) => void;
  /** The plan is no draft any more. */
  onMoved: () => void;
  onClose: () => void;
}

interface Chosen {
  user_id: string;
  email: string | null;
}

/** The owners and the deadline of a demand review. */
export function ReviewForm({ planId, label, from, onSet, onMoved, onClose }: ReviewFormProps) {
  const intl = useIntl();
  const id = useId();
  const search = useRef<HTMLInputElement>(null);
  const due = useRef<HTMLInputElement>(null);
  const [owners, setOwners] = useState<Chosen[]>(from?.owners ?? []);
  const [typed, setTyped] = useState("");
  const dueBefore = from === null ? "" : fieldOf(new Date(from.due_at));
  const [deadline, setDeadline] = useState(dueBefore);
  const [ownersWrong, setOwnersWrong] = useState<"missing" | "many">();
  const [dueWrong, setDueWrong] = useState<"missing" | "range">();
  const [code, setCode] = useState<string>();

  const text = typed.trim();
  const start = text.length < MIN_SEARCH ? undefined : text;
  const { found, choice, setChoice } = useFoundPeople(planId, start, true);
  const answer = start !== undefined && found?.start === start ? found : undefined;
  const people = (answer?.state === "ready" ? answer.people : []).filter(
    (one) => !owners.some((owner) => owner.user_id === one.user_id),
  );
  const active = Math.min(choice, people.length - 1);

  const choose = (person: Mentioned) => {
    if (owners.length >= MAX_OWNERS) {
      setOwnersWrong("many");
      return;
    }
    setOwners([...owners, person]);
    setOwnersWrong(undefined);
    setCode(undefined);
    setTyped("");
  };
  const remove = (userId: string) => {
    setOwners(owners.filter((one) => one.user_id !== userId));
    setOwnersWrong(undefined);
    setCode(undefined);
    search.current?.focus(); // the button is gone
  };

  const onKeyDown = (event: KeyboardEvent) => {
    if (event.nativeEvent.isComposing) return;
    const person = people[active];
    if (event.key === "Enter") {
      event.preventDefault(); // it chooses, and never sends the form
      if (person !== undefined) choose(person);
    } else if (event.key === "Escape") setTyped("");
    else if (person !== undefined && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
      event.preventDefault();
      setChoice((active + (event.key === "ArrowDown" ? 1 : people.length - 1)) % people.length);
    }
  };

  const send = async () => {
    setCode(undefined);
    // A deadline that was not touched stays as it is, also one that has passed.
    const time =
      from !== null && deadline === dueBefore
        ? { dueAt: from.due_at }
        : deadlineOf(deadline, new Date());
    const why = "wrong" in time ? time.wrong : undefined;
    setDueWrong(why);
    if (owners.length === 0) setOwnersWrong("missing");
    if (owners.length === 0) search.current?.focus();
    else if (why !== undefined) due.current?.focus();
    if (owners.length === 0 || "wrong" in time) return;
    try {
      const ids = owners.map((one) => one.user_id);
      onSet(await setReview(planId, ids, time.dueAt));
    } catch (error) {
      const refused = codeOf(error);
      if (refused === "plan_version_wrong_state") onMoved();
      else setCode(refused);
    }
  };

  const listId = `${id}-people`;
  const restarts =
    from !== null &&
    from.owners.some((one) => one.signed_at !== null) &&
    !sameOwners(
      from,
      owners.map((one) => one.user_id),
    );
  const nameOf = ({ email }: Chosen) =>
    email ?? intl.formatMessage({ id: "planning.review.noAddress" });
  return (
    <ActionForm
      label={label}
      action={intl.formatMessage({ id: "planning.review.save" })}
      code={code}
      message={reviewError}
      onSubmit={send}
      onClose={onClose}
    >
      <div className="flex max-w-md flex-col gap-2">
        <p id={`${id}-owners`} className="font-medium">
          {intl.formatMessage({ id: "planning.review.owners" })}
        </p>
        <ul aria-labelledby={`${id}-owners`} className="flex flex-col gap-1">
          {owners.map((one) => (
            <li key={one.user_id} className="flex items-center justify-between gap-3">
              <span className="min-w-0 break-words">{nameOf(one)}</span>
              <Button
                size="sm"
                variant="ghost"
                aria-label={intl.formatMessage(
                  { id: "planning.review.removeOwner" },
                  { name: nameOf(one) },
                )}
                onClick={() => {
                  remove(one.user_id);
                }}
              >
                {intl.formatMessage({ id: "planning.review.remove" })}
              </Button>
            </li>
          ))}
        </ul>
        <TextField
          ref={search}
          label={intl.formatMessage({ id: "planning.review.search" })}
          hint={intl.formatMessage({ id: "planning.review.searchHint" }, { most: MAX_OWNERS })}
          error={
            ownersWrong &&
            intl.formatMessage(
              { id: `planning.review.owners.${ownersWrong}` },
              { most: MAX_OWNERS },
            )
          }
          role="combobox"
          autoComplete="off"
          aria-autocomplete="list"
          aria-expanded={people.length > 0}
          aria-controls={people.length > 0 ? listId : undefined}
          aria-activedescendant={people.length > 0 ? optionId(listId, active) : undefined}
          value={typed}
          onChange={(event) => {
            setTyped(event.target.value);
          }}
          onKeyDown={onKeyDown}
        />
        {people.length > 0 && (
          <PeopleList
            id={listId}
            label={intl.formatMessage({ id: "planning.review.people" })}
            people={people}
            active={active}
            onChoose={choose}
          />
        )}
        <p role="status" className="text-fg-muted empty:sr-only">
          {answer?.state === "failed"
            ? intl.formatMessage({ id: "planning.comment.peopleFailed" })
            : answer !== undefined &&
              intl.formatMessage({ id: "planning.review.found" }, { count: people.length })}
        </p>
        <TextField
          ref={due}
          type="datetime-local"
          label={intl.formatMessage({ id: "planning.review.deadline" })}
          hint={intl.formatMessage({ id: "planning.review.deadlineHint" })}
          error={dueWrong && intl.formatMessage({ id: `planning.review.deadline.${dueWrong}` })}
          value={deadline}
          onChange={(event) => {
            setDeadline(event.target.value);
            setDueWrong(undefined);
            setCode(undefined);
          }}
        />
        {restarts && (
          <p role="status" className="font-medium text-warning">
            {intl.formatMessage({ id: "planning.review.restarts" })}
          </p>
        )}
      </div>
    </ActionForm>
  );
}
