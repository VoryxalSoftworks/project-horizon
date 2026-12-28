import { useIntl } from "react-intl";
import { cx } from "@horizon/web-kit/design-system";

import type { PersonHere } from "./useLivePlan";

/** Named one by one; the others are a number. */
const NAMED = 5;

/** A person on a cell, in words. */
export function usePersonWords() {
  const intl = useIntl();
  return (person: PersonHere) =>
    intl.formatMessage(
      { id: person.editing ? "planning.live.isEditing" : "planning.live.isHere" },
      { who: person.email ?? intl.formatMessage({ id: "planning.live.someone" }) },
    );
}

/** Who else has the plan open. It is not announced: people come and go all day, and nobody has to act on it. */
export function PeopleHere({ people, count }: { people: PersonHere[]; count: number }) {
  const intl = useIntl();
  if (count === 0) return null;
  const named = people.slice(0, NAMED);
  const label = intl.formatMessage({ id: "planning.live.people" });
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm">
      <span aria-hidden="true" className="font-medium">
        {label}:
      </span>
      <ul aria-label={label} className="flex flex-wrap items-center gap-x-3 gap-y-1">
        {named.map((person) => {
          const who = person.email ?? intl.formatMessage({ id: "planning.live.someone" });
          return (
            <li key={person.user_id}>
              {person.editing ? intl.formatMessage({ id: "planning.live.editing" }, { who }) : who}
            </li>
          );
        })}
        {count > named.length && (
          <li>
            {intl.formatMessage({ id: "planning.live.more" }, { count: count - named.length })}
          </li>
        )}
      </ul>
    </div>
  );
}

/** The sign of a cell that others are on: the first letter of one of them, or how many they are. Whoever edits comes first
 * and has a pencil. */
export function PresenceMark({ people }: { people: PersonHere[] }) {
  const words = usePersonWords();
  const [first] = people;
  if (first === undefined) return null;
  const isEditing = people.some((person) => person.editing);
  return (
    <>
      <span
        aria-hidden="true"
        data-people={isEditing ? "editing" : "here"}
        title={people.map(words).join("\n")}
        className={cx(
          "absolute right-0 top-0 rounded-bl-control px-1 text-[0.625rem] leading-3",
          isEditing ? "bg-accent text-on-accent" : "border-b border-l border-accent text-accent",
        )}
      >
        {people.length > 1 ? people.length : (first.email ?? "?").charAt(0).toUpperCase()}
        {isEditing && " ✎"}
      </span>
      <span className="sr-only">, {people.map(words).join(", ")}</span>
    </>
  );
}
