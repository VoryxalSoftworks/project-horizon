/** The mentions in the text of a comment. A person writes and reads addresses, "@ana@acme.com"; the API keeps the
 * places, "@[1]", and beside them who is at each one. */
import type { Comment, Person } from "./comments";

export const MAX_LENGTH = 2000; // characters, as the API counts them: with the places, not the addresses
export const MAX_MENTIONS = 10;
/** Characters of an address that the API needs to look for people. */
export const MIN_SEARCH = 2;

const PLACE = /@\[(\d{1,4})\]/;

/** Somebody whom the author chose from the list. */
export interface Mentioned {
  user_id: string;
  email: string;
}

export const hasEmail = (person: Person): person is Mentioned => person.email !== null;

export interface Written {
  text: string;
  mentions: string[];
}

/** Why a text cannot be sent. `place`: it has a "@[1]" of its own, which would name somebody. */
export type Wrong = "empty" | "long" | "people" | "place";

const escaped = (text: string) => text.replace(/[.*+?^${}()|[\]\\/-]/g, "\\$&");

/** The text as the API takes it. Of the `people` chosen, those whose address is still in it are mentioned; an address
 * that was typed and not chosen is only words. */
export function written(typed: string, people: readonly Mentioned[]): Written {
  const text = typed.trim();
  const byEmail = new Map(people.map((one) => [one.email, one.user_id]));
  if (byEmail.size === 0) return { text, mentions: [] };
  // Whole addresses only: "ana@acme.com" is not in "ana@acme.com.br", and is before the full stop of a sentence.
  const any = [...byEmail.keys()]
    .sort((one, other) => other.length - one.length)
    .map(escaped)
    .join("|");
  const found = new RegExp(
    `(?<![\\p{L}\\p{N}_.+-])@(${any})(?![\\p{L}\\p{N}_@+-]|\\.[\\p{L}\\p{N}])`,
    "gu",
  );
  const mentions: string[] = [];
  const placed = text.replace(found, (_, email: string) => {
    const userId = byEmail.get(email) ?? "";
    if (!mentions.includes(userId)) mentions.push(userId);
    return `@[${String(mentions.indexOf(userId) + 1)}]`;
  });
  return { text: placed, mentions };
}

export function wrongWith(typed: string, { text, mentions }: Written): Wrong | undefined {
  if (text === "") return "empty";
  if (PLACE.test(typed)) return "place";
  if (mentions.length > MAX_MENTIONS) return "people";
  if (Array.from(text).length > MAX_LENGTH) return "long";
  return undefined;
}

/** The start of an address that is being typed before the caret, after an "@" that begins a word; and where that "@"
 * is. */
export function typedAt(text: string, caret: number): { from: number; start: string } | undefined {
  const found = /(?:^|[\s(])@([^\s()]*)$/.exec(text.slice(0, caret));
  const start = found?.[1];
  if (start === undefined || start.length < MIN_SEARCH) return undefined;
  return { from: caret - start.length - 1, start };
}

/** The parts of a comment's text: words, or the person at a place. `null`: whoever was there has no account any more. */
export type Part = { words: string } | { person: Person | null };

export function partsOf(text: string, mentions: Comment["mentions"]): Part[] {
  return text.split(new RegExp(PLACE, "g")).flatMap((one, index): Part[] => {
    if (index % 2 === 0) return one === "" ? [] : [{ words: one }];
    return [{ person: mentions.find(({ place }) => place === Number(one)) ?? null }];
  });
}
