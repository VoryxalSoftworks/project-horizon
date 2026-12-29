/** The search of people by the start of their address: under a comment, and for the owners of a demand review. */
import { useEffect, useState } from "react";
import { cx } from "@horizon/web-kit/design-system";

import { findPeople } from "./comments";
import { hasEmail, type Mentioned } from "./mentions";

/** How long a start of an address waits for its next letter before it is looked for. */
export const TYPING_MS = 300;

export type Found =
  { start: string; state: "ready"; people: Mentioned[] } | { start: string; state: "failed" };

/** Whose address starts with `start`, once it was typed for a while; `mayApprove`: only those who may approve stages.
 * `choice` is the place of the one that Enter takes, the first for each answer. */
export function useFoundPeople(planId: string, start: string | undefined, mayApprove = false) {
  const [found, setFound] = useState<Found>();
  const [choice, setChoice] = useState(0);
  useEffect(() => {
    if (start === undefined) return;
    let current = true;
    const timer = setTimeout(() => {
      findPeople(planId, start, mayApprove).then(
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
  }, [planId, start, mayApprove]);
  return { found, choice, setChoice };
}

export const optionId = (listId: string, place: number) => `${listId}-${String(place)}`;

export interface PeopleListProps {
  id: string;
  label: string;
  people: Mentioned[];
  /** The place of the one that Enter takes. */
  active: number;
  onChoose: (person: Mentioned) => void;
}

/** Those found. The keys are the field's, which keeps the focus and names the active one. */
export function PeopleList({ id, label, people, active, onChoose }: PeopleListProps) {
  return (
    <ul
      id={id}
      role="listbox"
      aria-label={label}
      className="rounded-control border border-line bg-surface py-1"
    >
      {people.map((person, place) => (
        // eslint-disable-next-line jsx-a11y/click-events-have-key-events -- the keys are the field's
        <li
          key={person.user_id}
          id={optionId(id, place)}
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
            onChoose(person);
          }}
        >
          {person.email}
        </li>
      ))}
    </ul>
  );
}
