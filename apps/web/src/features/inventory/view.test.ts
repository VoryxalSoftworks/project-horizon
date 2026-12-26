import { describe, expect, it } from "vitest";

import { pickedOf, viewOf } from "./view";

describe("the view in the address", () => {
  it("keeps what the API takes, and leaves the rest out", () => {
    const whole = {
      ...{ scope: "north", by: "location", segment: "AX", location: "L1" },
      ...{ state: "at_risk", group: "L2" },
    };
    expect(viewOf(whole)).toEqual(whole);
    expect(
      viewOf({ by: "customer", segment: "DX", location: "", state: "bad", item: 7, other: "x" }),
    ).toEqual({ item: "7" });
    expect(viewOf({ location: "x".repeat(257), item: "a\0b" })).toEqual({});
  });

  it("has a group only next to a state, and one that the grouping can have", () => {
    expect(viewOf({ group: "AX" })).toEqual({});
    expect(viewOf({ state: "excess", group: "L1" })).toEqual({ state: "excess" });
    expect(viewOf({ state: "excess", group: "AX" })).toEqual({ state: "excess", group: "AX" });
    expect(viewOf({ state: "excess", group: "AX", item: "P1" })).toEqual({ item: "P1" });
  });
});

describe("what the list is of", () => {
  it("is a count's: its state, its group and what the groups are narrowed to", () => {
    expect(pickedOf({ segment: "AX", by: "location" })).toBeUndefined();
    expect(pickedOf({ state: "excess", segment: "AX", by: "location", group: "L1" })).toEqual({
      ...{ state: "excess", segment: "AX", location: "L1" },
    });
    expect(pickedOf({ state: "excess", location: "L1", group: "CZ" })).toEqual({
      ...{ state: "excess", segment: "CZ", location: "L1" },
    });
    expect(pickedOf({ state: "excess", location: "L1" })).toEqual({
      ...{ state: "excess", location: "L1" },
    });
  });

  it("is an item wherever it is", () => {
    expect(pickedOf({ item: "P1", segment: "AX" })).toEqual({ item: "P1" });
  });
});
