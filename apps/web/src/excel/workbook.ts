/** The sheets of the workbook: the only file that talks to Excel (ExcelApi 1.5, as the manifest asks for). */
import { changesOf, isSame, type Changes, type Table } from "./changes";
import type { Rows } from "./reading";
import { cellKey, codesOf, fromXml, seenAt, toXml, type Seen, type Snapshot } from "./snapshot";

/** The workbook's settings name the part that a table's snapshot is in. */
const settingOf = (tableId: string) => `horizon.table.${tableId}`;

const TITLES_AT = 2; // under the two lines that say what it is of
const PAGE = 200; // Excel on the web takes 5 MB a call
const COLUMNS = 10;

/** A text for a cell. The apostrophe makes Excel keep it as it is and show it without one: a code stays "007", and a
 * name that starts with "=" is no formula. */
const asText = (text: string): string => (text === "" ? "" : `'${text}`);

function area(
  sheet: Excel.Worksheet,
  row: number,
  column: number,
  height: number,
  width: number,
): Excel.Range {
  return sheet.getCell(row, column).getResizedRange(height - 1, width - 1);
}

export interface Titles {
  /** What the sheet is of, above the table: the plan, and what of it. */
  sheet: string;
  view: string;
  /** Of the columns with the names, one for each level. */
  names: string[];
}

/** Puts the rows of a plan in a new sheet, as a table, and opens it. */
export async function writeSheet(
  snapshot: Snapshot,
  names: Rows["names"],
  titles: Titles,
): Promise<void> {
  await Excel.run(async (context) => {
    const sheet = context.workbook.worksheets.add();
    const labels = snapshot.codes.flatMap((title, level) => [title, titles.names[level] ?? ""]);
    const width = labels.length + snapshot.titles.length;
    const height = snapshot.paths.length;
    area(sheet, 0, 0, 2, 1).values = [[asText(titles.sheet)], [asText(titles.view)]];
    const head = area(sheet, TITLES_AT, 0, 1, width);
    head.values = [[...labels, ...snapshot.titles].map(asText)];
    // One format for all, which Excel takes in place of a table of them.
    area(sheet, TITLES_AT + 1, labels.length, height, snapshot.titles.length).numberFormat =
      "#,##0.00" as unknown as string[][];
    for (let from = 0; from < height; from += PAGE) {
      const lines = snapshot.paths.slice(from, from + PAGE).map((path, place) => {
        const codes = codesOf(path, snapshot.outside);
        const row = from + place;
        const texts = codes.flatMap((code, level) => [code, names[row]?.[level] ?? ""]);
        return [...texts.map(asText), ...(snapshot.numbers[row] ?? [])];
      });
      area(sheet, TITLES_AT + 1 + from, 0, lines.length, width).values = lines;
      await context.sync();
    }
    const table = sheet.tables.add(area(sheet, TITLES_AT, 0, height + 1, width), true);
    table.load("id");
    const part = context.workbook.customXmlParts.add(toXml(snapshot));
    part.load("id");
    await context.sync();
    context.workbook.settings.add(settingOf(table.id), part.id);
    area(sheet, TITLES_AT, 0, 1, width).format.autofitColumns();
    sheet.activate();
    await context.sync();
  });
}

interface Opened {
  table: Excel.Table;
  part: Excel.CustomXmlPart;
  snapshot: Snapshot;
}

/** What a table was read from; undefined for a table that is not of a plan. */
async function planOf(
  context: Excel.RequestContext,
  table: Excel.Table,
): Promise<Opened | undefined> {
  const setting = context.workbook.settings.getItemOrNullObject(settingOf(table.id));
  setting.load("value");
  await context.sync();
  if (setting.isNullObject) return undefined;
  const part = context.workbook.customXmlParts.getItemOrNullObject(String(setting.value));
  part.load("id");
  await context.sync();
  if (part.isNullObject) return undefined;
  const xml = part.getXml();
  await context.sync();
  const snapshot = fromXml(xml.value);
  return snapshot === undefined ? undefined : { table, part, snapshot };
}

async function tableOf(context: Excel.RequestContext, table: Excel.Table): Promise<Table> {
  const head = table.getHeaderRowRange();
  head.load("values");
  const rows = table.getDataBodyRange();
  rows.load("values");
  await context.sync();
  const titles = (head.values as unknown[][])[0] ?? [];
  return { titles: titles.map(String), values: rows.values as unknown[][] };
}

export interface Sheet extends Changes {
  tableId: string;
  snapshot: Snapshot;
}

/** The plan in the sheet that is open, and what was changed there. */
export function readSheet(): Promise<Sheet | undefined> {
  return Excel.run(async (context) => {
    const { tables } = context.workbook.worksheets.getActiveWorksheet();
    tables.load("items/id");
    await context.sync();
    for (const table of tables.items) {
      const found = await planOf(context, table);
      if (found === undefined) continue;
      const { snapshot } = found;
      const changes = changesOf(snapshot, await tableOf(context, table));
      return { tableId: table.id, snapshot, ...changes };
    }
    return undefined;
  });
}

/** How an update of a sheet ended: `unreadable` when no row can be told by its codes any more. */
export type Refreshed = "done" | "gone" | "unreadable";

/** Puts newer numbers in a plan's table. `sent`: the cells whose change is in them, with the number and the `seq` of its
 * edit. Only what is written here has the new numbers behind it. Every other cell keeps the number that the person saw
 * and its `seq`: one with a change that was not sent, one with a formula, and one whose row or column is not there now.
 * Otherwise an edit that somebody made meanwhile would pass for seen, and be undone without a word. */
export function refreshSheet(
  { tableId, snapshot: before }: Pick<Sheet, "tableId" | "snapshot">,
  rows: Rows,
  sent: ReadonlyMap<string, Seen>,
): Promise<Refreshed> {
  return Excel.run(async (context) => {
    const table = context.workbook.tables.getItemOrNullObject(tableId);
    table.load("id");
    await context.sync();
    const found = table.isNullObject ? undefined : await planOf(context, table);
    if (found === undefined || JSON.stringify(found.snapshot) !== JSON.stringify(before))
      return "gone";
    const { part } = found;
    const known: Snapshot = { ...before, held: { ...before.held, ...Object.fromEntries(sent) } };
    const {
      changes,
      problems,
      rows: places,
      columns,
    } = changesOf(known, await tableOf(context, table));
    if (places.size === 0) return "unreadable";
    const kept = new Set([...changes, ...problems].map(({ key }) => key));
    const newest = new Map(rows.paths.map((path, row) => [JSON.stringify(path), row]));
    // By the path and the day, never by place: the plan can have other rows and periods than the sheet.
    const day = new Map(rows.periods.map((period, at) => [period, at]));
    const newRows = before.paths.map((path) => {
      const line = rows.numbers[newest.get(JSON.stringify(path)) ?? -1];
      return before.periods.map((period) => line?.[day.get(period) ?? -1]);
    });
    const written = new Set<string>();

    const body = table.getDataBodyRange();
    const all = [...columns];
    for (let from = 0; from < all.length; from += COLUMNS) {
      const some = all.slice(from, from + COLUMNS).map(([period, at]) => {
        const range = body.getColumn(at);
        range.load("formulas");
        return { period, range };
      });
      await context.sync();
      for (const { period, range } of some) {
        const cells = range.formulas as unknown[][];
        for (const [row, place] of places) {
          const key = cellKey(row, period);
          const number = newRows[row]?.[period];
          const now = cells[place]?.[0];
          if (number === undefined || kept.has(key)) continue;
          // A formula is the person's own, and so is a number typed since the table was read.
          if (typeof now !== "number" || !isSame(now, seenAt(known, row, period).number)) continue;
          cells[place] = [number];
          written.add(key);
        }
        range.formulas = cells;
      }
      await context.sync();
    }

    const held: Snapshot["held"] = {};
    const numbers = before.numbers.map((line, row) =>
      line.map((number, period) => {
        const key = cellKey(row, period);
        if (written.has(key)) return newRows[row]?.[period] ?? number;
        held[key] = seenAt(known, row, period);
        return number;
      }),
    );
    part.setXml(toXml({ ...before, numbers, held, seq: rows.seq }));
    await context.sync();
    return "done";
  });
}
