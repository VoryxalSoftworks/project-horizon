import { createIntl } from "react-intl";
import { describe, expect, it } from "vitest";

import { cellOf, readNumber, undone, type Edit } from "./edits";
import { merged } from "./useEdits";
import type { View } from "./view";

const view: View = {
  rows: [
    { hierarchy: "location", level: 2 },
    { hierarchy: "product", level: 3 },
    { hierarchy: "customer", level: 1 },
  ],
  open: [],
  filters: {},
};

describe("the cell of a row and a column", () => {
  it("is the series inside the row, at any level, and the period that starts there", () => {
    expect(cellOf(view, ["SP"], "2027-01-04")).toEqual({
      scope: [{ hierarchy: "location", level: 2, codes: ["SP"] }],
      first: "2027-01-04",
      last: "2027-01-04",
      demand_type: undefined,
    });
    expect(cellOf(view, ["SP", null, null], "2027-01-04").scope).toEqual([
      { hierarchy: "location", level: 2, codes: ["SP"] },
      { hierarchy: "product", level: 3, codes: [null] },
      { hierarchy: "customer", level: 1, codes: [null] },
    ]);
  });

  it("names only the lowest node of a hierarchy, which is inside the others", () => {
    const products: View = {
      ...view,
      rows: [3, 2, 1].map((level) => ({ hierarchy: "product", level })),
    };
    const inside = (path: (string | null)[]) => cellOf(products, path, "2027-01-04").scope;
    expect(inside(["BEB", "REF"])).toEqual([{ hierarchy: "product", level: 2, codes: ["REF"] }]);
    expect(inside([null, null, "SKU-9"])).toMatchObject([{ level: 1, codes: ["SKU-9"] }]);
    expect(inside([null, null])).toMatchObject([{ codes: [null] }, { codes: [null] }]);
  });

  it("keeps the filters and the demand of the view", () => {
    const filtered: View = { ...view, filters: { "product.1": ["A", "B"] }, type: "order" };
    expect(cellOf(filtered, ["SP"], "2027-01-04")).toMatchObject({
      scope: [{ codes: ["SP"] }, { hierarchy: "product", level: 1, codes: ["A", "B"] }],
      demand_type: "order",
    });
  });

  it.each([
    ["week", "2027-01-25", "2027-01-31"],
    ["month", "2028-02-01", "2028-02-29"],
    ["quarter", "2027-10-01", "2027-12-31"],
  ] as const)("has every period inside a %s", (bucket, start, last) => {
    expect(cellOf({ ...view, bucket }, ["SP"], start)).toMatchObject({ first: start, last });
  });

  it("is cut to the dates of the view", () => {
    const cut: View = { ...view, bucket: "month", first: "2027-01-10", last: "2027-02-14" };
    expect(cellOf(cut, ["SP"], "2027-01-01")).toMatchObject({
      first: "2027-01-10",
      last: "2027-01-31",
    });
    expect(cellOf(cut, ["SP"], "2027-02-01")).toMatchObject({
      first: "2027-02-01",
      last: "2027-02-14",
    });
  });
});

describe("a number that a person typed", () => {
  const read = (locale: string, text: string) =>
    readNumber(text, createIntl({ locale }).formatNumberToParts(12345.6));

  it.each([
    ["pt-BR", "72000", 72000],
    ["pt-BR", " 72.000 ", 72000],
    ["pt-BR", "1.234.567,89", 1234567.89],
    ["pt-BR", "0", 0],
    ["en", "1,234.5", 1234.5],
    ["en", "1.5", 1.5],
  ])("is read as %s writes it: %s", (locale, text, value) => {
    expect(read(locale, text)).toBe(value);
  });

  it.each([
    ["pt-BR", "1.5"], // one and a half, or a slip of fifteen hundred
    ["pt-BR", "0.500"], // a half, for who writes a point
    ["en", "0,500"],
    ["pt-BR", "12.34,5"],
    ["pt-BR", "1,234.5"],
    ["pt-BR", "-5"],
    ["pt-BR", ""],
    ["pt-BR", "+10%"],
    ["pt-BR", "1e5"],
    ["pt-BR", "9999999999999999"],
    ["en", "1,5"],
  ])("is never guessed in %s: %s", (locale, text) => {
    expect(read(locale, text)).toBeUndefined();
  });
});

const edit = (seq: number, change: Partial<Edit> = {}) =>
  ({ id: String(seq), seq, undoes: null, status: "applied", ...change }) as Edit;

describe("the list of edits", () => {
  it("knows which ones are undone, also when an undo is", () => {
    expect(undone([edit(1), edit(2, { undoes: 1 })])).toEqual(new Set([1]));
    const again = [edit(3, { undoes: 2 }), edit(2, { undoes: 1 }), edit(1)];
    expect(undone(again)).toEqual(new Set([2]));
    const going = [edit(2, { undoes: 1, status: "pending" }), edit(1)];
    expect([undone(going), undone(going, true)]).toEqual([new Set(), new Set([1])]);
    expect(undone([edit(2, { undoes: 1, status: "failed" }), edit(1)])).toEqual(new Set());
  });

  it("keeps the older pages, unless edits between them are missing or one of them waits", () => {
    const before = { edits: [edit(3), edit(2), edit(1)], next: "x", loading: false };
    const seqs = (found: { edits: Edit[] }) => found.edits.map(({ seq }) => seq);
    expect(seqs(merged(before, [edit(4), edit(3)], "y"))).toEqual([4, 3, 2, 1]);
    expect(merged(before, [edit(4), edit(3)], "y").next).toBe("x");
    expect(seqs(merged(before, [edit(9), edit(8)], "y"))).toEqual([9, 8]);
    const waits = { ...before, edits: [edit(3), edit(2, { status: "pending" })] };
    expect(merged(waits, [edit(4), edit(3)], "y")).toMatchObject({ next: "y" });
  });
});
