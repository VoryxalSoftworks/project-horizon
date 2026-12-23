import { describe, expect, it } from "vitest";

import { demand } from "./fixtures";
import { gaps, suggested, type Draft } from "./mapping";

const source = (header: string[]) => suggested(demand, header).sources.item_code;

describe("suggested", () => {
  it("takes the same name before one that is only alike, and none of several alike", () => {
    expect(source(["item_code", "Item Code"])).toEqual({ kind: "column", name: "item_code" });
    expect(source(["ITEM_CODE", "Item Code"])).toEqual({ kind: "column", name: "ITEM_CODE" });
    expect(source(["Item Code"])).toEqual({ kind: "column", name: "Item Code" });
    expect(source(["Item Code", "item-code"])).toEqual({ kind: "none" });
  });
});

describe("a fixed value", () => {
  const refused = (column: string, value: string, change: Partial<Draft> = {}) => {
    const draft = { ...suggested(demand, []), ...change };
    draft.sources[column] = { kind: "constant", value };
    return gaps(demand, draft)[column] === "wrongValue";
  };
  const comma = { decimalSeparator: "," };

  it.each([
    ["1.234,5", comma, false],
    ["1.5", comma, true],
    ["1,234.5", {}, false],
    ["-3", {}, false],
    ["10,5", {}, true],
    ["ten", {}, true],
  ])("reads the number %s as the file writes numbers", (value, change, expected) => {
    expect(refused("quantity", value, change)).toBe(expected);
  });

  it.each([
    ["2026-12-31", "%Y-%m-%d", false],
    ["31/12/2026", "%Y-%m-%d", true],
    ["31.12.2026", "%d.%m.%Y", false],
    ["31x12x2026", "%d.%m.%Y", true],
    ["Dec 2026", "%b %Y", false], // a saved format that only the API can check
  ])("reads the date %s in the format %s", (value, dateFormat, expected) => {
    expect(refused("period_start", value, { dateFormat })).toBe(expected);
  });
});
