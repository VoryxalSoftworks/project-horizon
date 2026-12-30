import { describe, expect, it } from "vitest";

import { changesOf, type Table } from "./changes";
import { fromXml, toXml, type Snapshot } from "./snapshot";

const snapshot: Snapshot = {
  planId: "01a2a8bc-0000-7000-8000-000000000001",
  view: {
    rows: [
      { hierarchy: "product", level: 3 },
      { hierarchy: "location", level: 2 },
    ],
    open: [],
    filters: { "customer.1": ["C-1"] },
    bucket: "month",
  },
  outside: "Fora da hierarquia",
  codes: ["Produto", "Local"],
  titles: ["01/01/2027", "01/02/2027"],
  periods: ["2027-01-01", "2027-02-01"],
  paths: [
    ["007", "SP"],
    ["LIM", null],
  ],
  numbers: [
    [100, 200],
    [0.1 + 0.2, 400],
  ],
  seq: 4,
  held: {},
};
const TITLES = ["Produto", "Nome", "Local", "01/01/2027", "01/02/2027"];
const read = (): Table => ({
  titles: TITLES,
  values: [
    ["007", "Bebidas", "SP", 100, 200],
    ["LIM", "Limpeza", "Fora da hierarquia", 0.3, 400],
  ],
});
function typed(row: number, column: number, value: unknown): Table {
  const table = read();
  return {
    ...table,
    values: table.values.map((line, place) =>
      place === row ? line.map((one, at) => (at === column ? value : one)) : line,
    ),
  };
}

describe("what was changed in a sheet", () => {
  it("a number typed in the sheet is a new total of its row and period", () => {
    const { changes, problems } = changesOf(snapshot, typed(0, 4, 250));
    expect(problems).toEqual([]);
    expect(changes).toEqual([
      {
        key: "0:1",
        path: ["007", "SP"],
        period: "2027-02-01",
        cell: {
          scope: [
            { hierarchy: "product", level: 3, codes: ["007"] },
            { hierarchy: "location", level: 2, codes: ["SP"] },
            { hierarchy: "customer", level: 1, codes: ["C-1"] },
          ],
          first: "2027-02-01",
          last: "2027-02-28",
          demand_type: undefined,
        },
        seen: { number: 200, seq: 4 },
        value: 250,
      },
    ]);
  });

  it("finds rows by their codes after a sort", () => {
    const table = typed(0, 3, 111);
    const { changes } = changesOf(snapshot, { ...table, values: [...table.values].reverse() });
    expect(changes.map(({ path, value }) => [path, value])).toEqual([[["007", "SP"], 111]]);
  });

  it("finds periods by their titles after the columns were moved", () => {
    const { titles, values } = typed(0, 3, 111);
    const { changes } = changesOf(snapshot, {
      titles: ["Minha conta", ...[...titles].reverse()],
      values: values.map((line) => [1, ...[...line].reverse()]),
    });
    expect(changes.map(({ period, value }) => [period, value])).toEqual([["2027-01-01", 111]]);
  });

  it("a formula counts by its value", () => {
    // Excel gives the value of a formula, and the text of an error for one that has none.
    expect(changesOf(snapshot, typed(0, 3, 100)).changes).toEqual([]);
    expect(changesOf(snapshot, typed(0, 3, "#DIV/0!")).problems).toMatchObject([
      { key: "0:0", why: "text" },
    ]);
  });

  it("an empty cell is not zero", () => {
    const { changes, problems } = changesOf(snapshot, typed(1, 4, ""));
    expect(changes).toEqual([]);
    expect(problems).toEqual([
      { key: "1:1", why: "empty", row: "LIM · Fora da hierarquia", period: "2027-02-01" },
    ]);
    expect(changesOf(snapshot, typed(1, 4, 0)).changes).toHaveLength(1);
  });

  it("a number that Excel only rounded is no change", () => {
    expect(0.1 + 0.2).not.toBe(0.3);
    expect(changesOf(snapshot, read())).toMatchObject({ changes: [], problems: [] });
  });

  it.each([
    ["12 mil", "text"],
    [true, "text"],
    [-1, "negative"],
    [1e16, "too_large"],
  ])("refuses %s as a total", (value, why) => {
    const { changes, problems } = changesOf(snapshot, typed(0, 3, value));
    expect(changes).toEqual([]);
    expect(problems).toMatchObject([{ key: "0:0", why }]);
  });

  it("refuses a row that was not read, and one that is there twice, and takes the others", () => {
    const { titles, values } = typed(1, 3, 9);
    const [first = [], second = []] = values;
    const { changes, problems } = changesOf(snapshot, {
      titles,
      values: [first, first, second, ["NOVO", "", "SP", 1, 2], ["", "", "", "", ""]],
    });
    expect(changes.map(({ path }) => path)).toEqual([["LIM", null]]);
    expect(problems.map(({ why, row }) => [why, row])).toEqual([
      ["unknown_row", "NOVO · SP"],
      ["same_row", "007 · SP"],
    ]);
  });

  it("says which column is gone, and changes nothing without the codes", () => {
    const rename = (from: string): Table => ({
      titles: TITLES.map((title) => (title === from ? "Outro" : title)),
      values: typed(0, 4, 1).values,
    });
    expect(changesOf(snapshot, rename("01/01/2027"))).toMatchObject({
      changes: [{ period: "2027-02-01" }],
      problems: [{ why: "no_column", row: "01/01/2027" }],
    });
    expect(changesOf(snapshot, rename("Local"))).toMatchObject({
      changes: [],
      problems: [{ why: "no_column", row: "Local" }],
    });
  });
});

describe("what a workbook remembers", () => {
  it("comes back whole, whatever the names have", () => {
    const odd: Snapshot = {
      ...snapshot,
      codes: ['<a> & "b" ]]>', "ação \u0001 \ud800"],
      held: { "0:1": { number: 5, seq: 7 } },
    };
    expect(fromXml(toXml(odd))).toEqual(odd);
  });

  it.each([
    ["other XML", "<a/>"],
    ["what is no XML", "<plan"],
    ["another shape", toXml({ ...snapshot, numbers: [[1]] })],
    ["an id that is a path", toXml({ ...snapshot, planId: "../../v1/users" })],
    ["a number that is none", toXml(snapshot).replace("400", "null")],
  ])("is not taken from %s", (_what, xml) => {
    expect(fromXml(xml)).toBeUndefined();
  });
});
