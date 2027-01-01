import { describe, expect, it } from "vitest";

import { readItems, writeItems } from "./terms";

describe("the items of a share", () => {
  it("are read back as they were written, whatever their codes have", () => {
    const items = [
      { item_code: "A", own_code: null },
      { item_code: "B", own_code: "789" },
      { item_code: "AB;12", own_code: null },
      { item_code: "AB;13", own_code: "x;y" },
    ];
    expect(readItems(writeItems(items)).found).toEqual(items);
  });

  it("may have spaces around them, and empty lines between", () => {
    expect(readItems("  A ; 1  \r\n \t \n B\t").found).toEqual([
      { item_code: "A", own_code: "1" },
      { item_code: "B", own_code: null },
    ]);
  });
});
