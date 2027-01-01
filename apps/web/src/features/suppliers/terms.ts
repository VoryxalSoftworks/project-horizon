/** What is written in the form of a share, as the API takes it. */
import type { ShareTerms } from "./api";

export const MAX_ITEMS = 2_000;
export const MAX_LOCATIONS = 200;
export const MAX_PERIODS = 52;
export const MAX_LINES = 5_000; // items times locations, when they are shown one by one

export type Places = "all" | "some" | "each";
type Item = ShareTerms["items"][number];

export interface Written<T> {
  found: T[];
  /** A code that comes twice. */
  repeated?: string;
}

const linesOf = (text: string) =>
  text
    .split(/\r?\n/)
    .map((line) => line.trimStart().replace(/[^\S\t]+$/, "")) // a tab at the end says that no code comes
    .filter((line) => line !== "");

function firstRepeated(codes: readonly string[]): string | undefined {
  const seen = new Set<string>();
  return codes.find((code) => seen.size === seen.add(code).size);
}

/** An item in each line, and the supplier's own code after a tab, as a spreadsheet copies two columns, or after a
 * semicolon. */
export function readItems(text: string): Written<Item> {
  const found = linesOf(text).map((line): Item => {
    const mark = line.includes("\t") ? "\t" : ";";
    const at = line.indexOf(mark);
    if (at < 0) return { item_code: line, own_code: null };
    const own = line.slice(at + 1).trim();
    return { item_code: line.slice(0, at).trim(), own_code: own === "" ? null : own };
  });
  return { found, repeated: firstRepeated(found.map(({ item_code: code }) => code)) };
}

/** A location in each line. */
export function readLocations(text: string): Written<string> {
  const found = linesOf(text).map((line) => line.trim());
  return { found, repeated: firstRepeated(found) };
}

export function writeItems(items: readonly Item[]): string {
  return items
    .map(({ item_code: code, own_code: own }) => {
      if (own != null) return `${code}${code.includes(";") ? "\t" : ";"}${own}`;
      return code.includes(";") ? `${code}\t` : code;
    })
    .join("\n");
}

export function placesOf({
  locations,
  by_location: each,
}: Pick<ShareTerms, "locations" | "by_location">): Places {
  if (each) return "each";
  return locations == null ? "all" : "some";
}
