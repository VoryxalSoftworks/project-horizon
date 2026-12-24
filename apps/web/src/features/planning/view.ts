/** What the grid shows, as the address holds it, so that a view can be reloaded and shared. */

export const HIERARCHIES = ["product", "location", "customer", "channel"] as const;
export type Hierarchy = (typeof HIERARCHIES)[number];
export const BUCKETS = ["week", "month", "quarter"] as const;
export type Bucket = (typeof BUCKETS)[number];

export interface Level {
  hierarchy: Hierarchy;
  level: number; // 1: the items, locations, customers or channels; then the nodes above them
}

/** The levels of each hierarchy, from 1 up; without a name where the plan has no version of the hierarchy. */
export type Levels = Record<Hierarchy, { level: number; name?: string }[]>;

/** The codes from the first level down to a row. null: the row of the series under no node. */
export type Path = (string | null)[];

export interface View {
  /** The levels of the rows, each inside the one before. */
  rows: Level[];
  /** The open rows. */
  open: Path[];
  /** Codes by level ("product.3"): a series passes every level, with any of its codes. */
  filters: Record<string, string[]>;
  /** Without one, the forecast's own periods. */
  bucket?: Bucket;
  first?: string;
  last?: string;
}

/** The view in the address: without what is the default. */
export interface ViewSearch {
  rows?: string;
  open?: Path[];
  filters?: Record<string, string[]>;
  bucket?: Bucket;
  first?: string;
  last?: string;
}

const MAX_CODES = 200; // of a level's filter, as the API takes
/** Servers refuse a longer address when the page is loaded again. */
const MAX_ADDRESS = 6000;

export function levelName({ hierarchy, level }: Level): string {
  return `${hierarchy}.${String(level)}`;
}

const LEVEL = /^(product|location|customer|channel)\.[1-8]$/;

/** The levels in "product.3,location.1"; none when one of them is no level. */
export function rowsOf(text: string): Level[] {
  const names = text.split(",");
  if (!names.every((name) => LEVEL.test(name))) return [];
  return names.map((name) => {
    const [hierarchy, level] = name.split(".");
    return { hierarchy: hierarchy as Hierarchy, level: Number(level) };
  });
}

function isCode(value: unknown): value is string {
  // Half of a character pair cannot be put in an address.
  return (
    typeof value === "string" &&
    value.length <= 64 &&
    value !== "" &&
    !/[\0\p{Surrogate}]/u.test(value)
  );
}

function dayOf(value: unknown): string | undefined {
  if (typeof value !== "string" || !/^(19|20|21)\d\d-\d\d-\d\d$/.test(value)) return undefined;
  const day = new Date(`${value}T00:00:00Z`);
  // 31 February is another day, or none
  return !Number.isNaN(day.getTime()) && day.toISOString().startsWith(value) ? value : undefined;
}

/** What the address says, without what cannot be a view. */
export function searchOf(search: Record<string, unknown>): ViewSearch {
  const { rows, open, filters, bucket } = search;
  const kept: ViewSearch = {
    rows: typeof rows === "string" && rowsOf(rows).length > 0 ? rows : undefined,
    open: Array.isArray(open)
      ? open.filter(
          (path): path is Path =>
            Array.isArray(path) &&
            path.length > 0 &&
            path.every((code) => code === null || isCode(code)),
        )
      : undefined,
    filters:
      typeof filters === "object" && filters !== null
        ? Object.fromEntries(
            Object.entries(filters).filter(
              (one): one is [string, string[]] =>
                rowsOf(one[0]).length === 1 &&
                Array.isArray(one[1]) &&
                one[1].length > 0 &&
                one[1].length <= MAX_CODES &&
                one[1].every(isCode),
            ),
          )
        : undefined,
    bucket: BUCKETS.find((one) => one === bucket),
    first: dayOf(search.first),
    last: dayOf(search.last),
  };
  return Object.fromEntries(Object.entries(kept).filter(([, value]) => value !== undefined));
}

/** The rows of a plan no one has changed: the products, from the top of their hierarchy to the items. */
export function defaultRows(levels: Levels): Level[] {
  return levels.product
    .map(({ level }) => ({ hierarchy: "product" as const, level }))
    .sort((one, other) => other.level - one.level);
}

/** The view of the address for a plan: what its hierarchies do not have is left out. */
export function viewOf(search: ViewSearch, levels: Levels): View {
  const known = ({ hierarchy, level }: Level) =>
    levels[hierarchy].some((one) => one.level === level);
  const asked = rowsOf(search.rows ?? "");
  const goDown = asked.every((one, place) =>
    asked.slice(0, place).every((up) => up.hierarchy !== one.hierarchy || up.level > one.level),
  );
  const rows = asked.length > 0 && goDown && asked.every(known) ? asked : defaultRows(levels);
  return {
    rows,
    open: (search.open ?? []).filter((path) => path.length < rows.length),
    filters: Object.fromEntries(
      Object.entries(search.filters ?? {}).filter(([name]) => rowsOf(name).every(known)),
    ),
    bucket: search.bucket,
    first: search.first,
    last: search.last,
  };
}

/** The address of a view. */
export function addressOf(view: View, levels: Levels): ViewSearch {
  const rows = view.rows.map(levelName).join(",");
  return {
    rows: rows === defaultRows(levels).map(levelName).join(",") ? undefined : rows,
    open: view.open.length > 0 ? view.open : undefined,
    filters: Object.keys(view.filters).length > 0 ? view.filters : undefined,
    bucket: view.bucket,
    first: view.first,
    last: view.last,
  };
}

/** Whether the address can be loaded again, and the API takes its filters. */
export function fitsAddress(search: ViewSearch): boolean {
  if (Object.values(search.filters ?? {}).some((codes) => codes.length > MAX_CODES)) return false;
  return encodeURIComponent(JSON.stringify(search)).length <= MAX_ADDRESS;
}

/** The levels that can go inside the rows: those of one hierarchy go down. */
export function levelsInside(rows: Level[], levels: Levels): Level[] {
  return HIERARCHIES.flatMap((hierarchy) => {
    const lowest = Math.min(
      ...rows.filter((row) => row.hierarchy === hierarchy).map((row) => row.level),
    ); // Infinity without one
    return levels[hierarchy]
      .filter(({ level }) => level < lowest)
      .map(({ level }) => ({ hierarchy, level }))
      .reverse();
  });
}

export const pathKey = (path: Path): string => JSON.stringify(path);

/** The view with the row open, or closed: the rows open inside it stay so for the next time. */
export function toggled(view: View, path: Path): View {
  const key = pathKey(path);
  const others = view.open.filter((one) => pathKey(one) !== key);
  return { ...view, open: others.length < view.open.length ? others : [...view.open, path] };
}

/** The view with one more code in a level's filter. */
export function withFilter(view: View, level: string, code: string): View {
  const codes = view.filters[level] ?? [];
  if (codes.includes(code)) return view;
  return { ...view, filters: { ...view.filters, [level]: [...codes, code] } };
}

export function withoutFilter(view: View, level: string, code: string): View {
  const { [level]: codes = [], ...others } = view.filters;
  const left = codes.filter((one) => one !== code);
  return { ...view, filters: left.length > 0 ? { ...others, [level]: left } : others };
}
