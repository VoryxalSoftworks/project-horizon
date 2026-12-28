/** What the inventory health screen shows, as its address holds it: to reload, to share and to go back to. */
import type { StockState } from "./api";

/** In the order of the lists: the ones to act on first. */
export const STATES: readonly StockState[] = [
  "out_of_stock",
  "at_risk",
  "excess",
  "healthy",
  "no_balance",
  "no_levels",
];
const LONGEST_CODE = 256; // as the API takes it

export type By = "segment" | "location";

export interface View {
  /** The forecast's scope; the first one without it. */
  scope?: string;
  /** What the groups are; segments without it. */
  by?: By;
  /** What the groups are narrowed to. */
  segment?: string;
  location?: string;
  /** The list under the groups: of this state, of the group with this code, or of an item. */
  state?: StockState;
  group?: string;
  item?: string;
}

/** What the list under the groups is of. */
export interface Picked {
  state?: StockState;
  segment?: string;
  location?: string;
  item?: string;
}

const SEGMENT = /^[ABC][XYZ]$/;

/** A code of the address, unless the API would refuse it. */
export function codeIn(value: unknown, longest: number): string | undefined {
  const given = typeof value === "number" ? String(value) : value; // the router reads "42" as a number
  return typeof given === "string" &&
    given !== "" &&
    given.length <= longest &&
    !given.includes("\0")
    ? given
    : undefined;
}

/** What the address says, without what the API would refuse. */
export function viewOf(search: Record<string, unknown>): View {
  const text = (name: string) => codeIn(search[name], LONGEST_CODE);
  const by = search.by === "location" ? "location" : undefined;
  const state = STATES.find((one) => one === search.state);
  const item = text("item");
  const group = text("group");
  const segment = text("segment");
  const view: View = {
    scope: text("scope"),
    by,
    segment: segment !== undefined && SEGMENT.test(segment) ? segment : undefined,
    location: text("location"),
    item,
    state: item === undefined ? state : undefined, // an item is looked up whatever its state
    group:
      item === undefined &&
      state !== undefined &&
      group !== undefined &&
      (by === "location" || SEGMENT.test(group))
        ? group
        : undefined,
  };
  return Object.fromEntries(Object.entries(view).filter(([, value]) => value !== undefined));
}

/** What the list is of; undefined while nothing was chosen. */
export function pickedOf({ by, segment, location, state, group, item }: View): Picked | undefined {
  if (item !== undefined) return { item };
  if (state === undefined) return undefined;
  if (group === undefined) return { state, segment, location };
  return by === "location"
    ? { state, segment, location: group }
    : { state, segment: group, location };
}

/** The same groups, with nothing listed under them. */
export function groupsOf({ scope, by, segment, location }: View): View {
  return { scope, by, segment, location };
}
