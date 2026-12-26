import { describe, expect, it } from "vitest";

import {
  addressOf,
  defaultRows,
  fitsAddress,
  gridKey,
  levelName,
  levelsInside,
  searchOf,
  toggled,
  viewOf,
  withFilter,
  withoutFilter,
  type Levels,
  type ViewSearch,
} from "./view";

const upTo = (top: number) => Array.from({ length: top }, (_, place) => ({ level: place + 1 }));
const levels: Levels = {
  product: upTo(8),
  location: upTo(3),
  customer: upTo(1),
  channel: upTo(1),
};
const rowNames = (rows: string) => viewOf({ rows }, levels, []).rows.map(levelName);

describe("the view in the address", () => {
  it("is read back as it was written, for levels of the four hierarchies", () => {
    const search = {
      rows: "product.8,location.3,product.1,customer.1,location.1,channel.1",
      open: [["A"], [null, "SP"]],
      filters: { "product.3": ["X", "Y"], "channel.1": ["WEB"] },
      bucket: "month" as const,
      first: "2027-01-04",
      last: "2027-06-30",
      ranges: true as const,
    };
    expect(searchOf(search)).toEqual(search);
    expect(addressOf(viewOf(search, levels, []), levels, [])).toEqual(search);
  });

  it("shows the ranges only when it says so", () => {
    expect(viewOf(searchOf({}), levels, []).ranges).toBeUndefined();
    for (const other of [false, "true", 1]) expect(searchOf({ ranges: other })).toEqual({});
  });

  it("depends on neither the open rows nor the ranges for its numbers", () => {
    const view = viewOf({ bucket: "week" }, levels, []);
    const key = gridKey("plan", view);
    expect(gridKey("plan", { ...view, open: [["A"]], ranges: true })).toBe(key);
    expect(gridKey("plan", { ...view, bucket: "month" })).not.toBe(key);
    expect(gridKey("other", view)).not.toBe(key);
  });

  it("says nothing of the default view: the products from the top down", () => {
    const view = viewOf({}, levels, []);
    expect(view.rows).toEqual(defaultRows(levels));
    expect(view.rows.map((row) => row.level)).toEqual([8, 7, 6, 5, 4, 3, 2, 1]);
    expect(Object.values(addressOf(view, levels, [])).filter((one) => one !== undefined)).toEqual(
      [],
    );
  });

  it("shows one demand of a plan with several: the chosen one, or orders first", () => {
    const several = ["invoice", "order"] as const;
    const type = (search: ViewSearch) => viewOf(search, levels, several).type;
    expect(type({})).toBe("order");
    expect(type({ type: "invoice" })).toBe("invoice");
    expect(type({ type: "pos" })).toBe("order"); // the plan has none
    expect(addressOf(viewOf({ type: "invoice" }, levels, several), levels, several).type).toBe(
      "invoice",
    );
    expect(addressOf(viewOf({}, levels, several), levels, several).type).toBeUndefined();
    expect(viewOf({ type: "order" }, levels, ["order"]).type).toBeUndefined();
    expect(viewOf({ type: "pos" }, levels, null).type).toBe("pos"); // not known yet: the API says
    expect(searchOf({ type: "sales" })).toEqual({});
  });

  it("keeps out what is no view", () => {
    expect(
      searchOf({
        rows: "product.9",
        open: [["A"], [], "B", [3], ["\0"], ["\ud800"], ["x".repeat(65)]],
        filters: {
          "product.3": [],
          "product.03": ["A"],
          "product.3.x": ["A"],
          "x.1": ["A"],
          "location.1": ["L", 2],
          "location.2": ["SP"],
        },
        bucket: "year",
        first: "2027-02-31",
        last: 5,
      }),
    ).toEqual({ open: [["A"]], filters: { "location.2": ["SP"] } });
  });

  it("falls back to the default for levels the plan does not have or that do not go down", () => {
    const usual = defaultRows(levels).map(levelName);
    expect(rowNames("customer.2")).toEqual(usual);
    expect(rowNames("product.1,product.2")).toEqual(usual);
    expect(rowNames("product.2,product.2")).toEqual(usual);
    expect(rowNames("product.2,location.1,product.1")).toHaveLength(3);
    expect(viewOf({ filters: { "customer.2": ["A"] } }, levels, []).filters).toEqual({});
  });

  it("knows when it is too long to be loaded again", () => {
    const open = (count: number) =>
      Array.from({ length: count }, (_, place) => [`CODE-${String(place)}`]);
    expect(fitsAddress({ open: open(100) })).toBe(true);
    expect(fitsAddress({ open: open(1000) })).toBe(false);
    const codes = Array.from({ length: 201 }, (_, place) => String(place)); // more than the API takes
    expect(fitsAddress({ filters: { "product.1": codes } })).toBe(false);
  });
});

describe("changing the view", () => {
  it("offers inside the rows only the levels that go down", () => {
    const rows = viewOf({ rows: "product.3,location.1" }, levels, []).rows;
    expect(levelsInside(rows, levels).map(levelName)).toEqual([
      "product.2",
      "product.1",
      "customer.1",
      "channel.1",
    ]);
  });

  it("closes a row without closing those inside it", () => {
    const view = viewOf({ open: [["A"], ["A", "B"]] }, levels, []);
    expect(toggled(view, ["A"]).open).toEqual([["A", "B"]]);
    expect(toggled(toggled(view, ["A"]), ["A"]).open).toEqual([["A", "B"], ["A"]]);
  });

  it("adds a code to a level's filter once, and drops the filter with its last code", () => {
    const one = withFilter(viewOf({}, levels, []), "product.2", "A");
    expect(withFilter(one, "product.2", "A")).toEqual(one);
    const two = withFilter(one, "product.2", "B");
    expect(two.filters).toEqual({ "product.2": ["A", "B"] });
    expect(withoutFilter(withoutFilter(two, "product.2", "A"), "product.2", "B").filters).toEqual(
      {},
    );
  });
});
