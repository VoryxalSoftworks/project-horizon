/** A column mapping while it is edited: each canonical column takes a column of the file, a fixed value or nothing. */
import type { Dataset, DatasetColumn, MappingBody, SavedMapping } from "./api";

export type Source =
  { kind: "none" } | { kind: "column"; name: string } | { kind: "constant"; value: string };

export type Bucket = NonNullable<MappingBody["grain"]>["bucket"];

export interface Draft {
  sources: Record<string, Source>; // by canonical column
  dateFormat: string;
  decimalSeparator: string;
  bucket: Bucket | "";
}

/** The date formats offered, with 31 December 2026 in each, which reads the same in every language. */
export const DATE_FORMATS: Record<string, string> = {
  "%d/%m/%Y": "31/12/2026",
  "%Y-%m-%d": "2026-12-31",
  "%Y%m%d": "20261231",
  "%d-%m-%Y": "31-12-2026",
  "%d.%m.%Y": "31.12.2026",
  "%d/%m/%y": "31/12/26",
  "%m/%d/%Y": "12/31/2026",
};

const NONE: Source = { kind: "none" };

function simplified(name: string): string {
  return name.toLowerCase().replace(/[^\p{L}\p{N}]/gu, "");
}

/** A first draft: the file's columns that have a canonical column's name, but for case, spaces and signs. */
export function suggested(dataset: Dataset, header: readonly string[]): Draft {
  const match = (wanted: string) => {
    const exact = header.find((name) => name.toLowerCase() === wanted);
    const alike = header.filter((name) => simplified(name) === simplified(wanted));
    return exact ?? (alike.length === 1 ? alike[0] : undefined); // several alike: the user chooses
  };
  const sources = Object.fromEntries(
    dataset.columns.map(({ name }): [string, Source] => {
      const found = match(name);
      return [name, found === undefined ? NONE : { kind: "column", name: found }];
    }),
  );
  return { sources, dateFormat: "%Y-%m-%d", decimalSeparator: ".", bucket: "" };
}

/** The draft of a mapping saved for a file with the same columns, whose names may differ in case or order. */
export function draftOf(dataset: Dataset, header: readonly string[], saved: SavedMapping): Draft {
  const sources = Object.fromEntries(
    dataset.columns.map(({ name }): [string, Source] => {
      const constant = saved.constants[name];
      if (constant !== undefined) return [name, { kind: "constant", value: constant }];
      const wanted = saved.columns[name]?.toLowerCase();
      const found = header.find((column) => column.toLowerCase() === wanted);
      return [name, found === undefined ? NONE : { kind: "column", name: found }];
    }),
  );
  return {
    sources,
    dateFormat: saved.options.date_format,
    decimalSeparator: saved.options.decimal_separator,
    bucket: saved.grain?.bucket ?? "",
  };
}

/** Whether a fixed value is of the column's type as the file would write it (backend: domain/conform.py). */
function fits(type: DatasetColumn["type"], value: string, draft: Draft): boolean {
  const text = value.trim();
  if (type === "date") {
    const parts: Record<string, string> = {
      d: "\\d{1,2}",
      m: "\\d{1,2}",
      y: "\\d{2}",
      Y: "\\d{4}",
    };
    const directives = [...draft.dateFormat.matchAll(/%(.)/g)].map(([, one]) => one ?? "");
    if (directives.some((one) => !(one in parts))) return true; // a saved format this page does not offer
    const pattern = draft.dateFormat
      .replaceAll(".", "\\.")
      .replace(/%(.)/g, (_, one: string) => parts[one] ?? "");
    return new RegExp(`^${pattern}$`).test(text);
  }
  if (type === "string") return true;
  const [decimal, grouping] = draft.decimalSeparator === "," ? [",", "\\."] : ["\\.", ","];
  const whole = `[+-]?(\\d{1,3}(${grouping}\\d{3})+|\\d+)`;
  const fraction = type === "int64" ? "" : `(${decimal}\\d+)?`;
  return new RegExp(`^${whole}${fraction}$`).test(text);
}

export type Gap = "missing" | "missingValue" | "wrongValue";

/** What the draft lacks or has wrong, by canonical column (`bucket` for the period). Empty: it can be saved. */
export function gaps(dataset: Dataset, draft: Draft): Record<string, Gap> {
  const found: Record<string, Gap> = {};
  for (const { name, required, type } of dataset.columns) {
    const source = draft.sources[name] ?? NONE;
    const needed = required || (dataset.grain?.required_keys.includes(name) ?? false);
    if (source.kind === "none" && needed) found[name] = "missing";
    if (source.kind === "constant") {
      if (source.value.trim() === "") found[name] = "missingValue";
      else if (!fits(type, source.value, draft)) found[name] = "wrongValue";
    }
  }
  if (dataset.grain !== null && draft.bucket === "") found.bucket = "missingValue";
  return found;
}

/** The draft as the API takes it. The grain's keys are the key columns that are given: the API accepts no other. */
export function mappingOf(dataset: Dataset, draft: Draft): MappingBody {
  const columns: Record<string, string> = {};
  const constants: Record<string, string> = {};
  for (const { name } of dataset.columns) {
    const source = draft.sources[name] ?? NONE;
    if (source.kind === "column") columns[name] = source.name;
    if (source.kind === "constant") constants[name] = source.value.trim();
  }
  const given = (key: string) => key in columns || key in constants;
  return {
    columns,
    constants,
    options: { date_format: draft.dateFormat, decimal_separator: draft.decimalSeparator },
    grain:
      dataset.grain === null || draft.bucket === ""
        ? null
        : { keys: dataset.grain.keys.filter(given), bucket: draft.bucket },
  };
}
