import { describe, expect, it } from "vitest";

import type { Edit } from "./edits";
import { lockOn, markOf } from "./locks";

const lock = (seq: number, codes: string[], first: string, last = first): Edit => ({
  id: String(seq),
  seq,
  base_seq: 0,
  operation: "lock",
  value: 0,
  undoes: null,
  carried_from: null,
  rule: null,
  reference_periods: null,
  basis: null,
  scope: [
    { hierarchy: "location", level: 2, codes: ["SP"] },
    { hierarchy: "product", level: 3, codes },
  ],
  first,
  last,
  demand_type: "order",
  reason: "",
  created_by: "",
  created_at: "",
  status: "applied",
  series: null,
  delta: null,
  error_code: null,
});
const cell = (codes: string[]) => ({
  scope: [
    { hierarchy: "product" as const, level: 3, codes },
    { hierarchy: "location" as const, level: 2, codes: ["SP"] },
  ],
});

describe("lockOn", () => {
  const week = { first: "2027-01-04", last: "2027-01-04", own: true, whole: true };
  const month = { first: "2027-01-01", last: "2027-01-31", own: false, whole: true };

  it("finds the lock of exactly these cells, whatever the order of their scope", () => {
    const locks = [lock(1, ["B", "A"], "2027-01-04")];
    expect(lockOn(locks, cell(["A", "B"]), week)?.seq).toBe(1);
    expect(lockOn(locks, cell(["A"]), week)).toBeUndefined();
    expect(lockOn(locks, { ...cell(["A", "B"]), demand_type: "shipment" }, week)).toBeUndefined();
    expect(lockOn([lock(1, ["A"], "2027-01-04", "2027-01-11")], cell(["A"]), week)).toBeUndefined();
  });

  it("of a longer period, names a lock only when it can be no other", () => {
    const one = lock(1, ["A"], "2027-01-04", "2027-01-25");
    expect(lockOn([one], cell(["A"]), month)?.seq).toBe(1);
    expect(lockOn([one], cell(["A"]), { ...month, whole: false })).toBeUndefined();
    // Another lock, of more, has the other weeks: this one is not what holds the cell.
    expect(lockOn([lock(1, ["A"], "2027-01-04")], cell(["A"]), month)).toBeUndefined();
    expect(lockOn([one, lock(2, ["A"], "2027-01-04")], cell(["A"]), month)?.seq).toBe(1);
    expect(lockOn([one, { ...one, seq: 2 }], cell(["A"]), month)).toBeUndefined();
    expect(
      lockOn([lock(1, ["A"], "2027-01-25", "2027-02-01")], cell(["A"]), month),
    ).toBeUndefined();
  });
});

describe("markOf", () => {
  it("tells whole from part, and none", () => {
    const row = { code: "A", locked: [3, 2, 0], partly: [0, 1, 0] };
    expect(markOf(row, 0, 3)?.whole).toBe(true);
    expect(markOf(row, 1, 3)).toMatchObject({ whole: false, locked: 2, partly: 1 });
    expect(markOf(row, 2, 3)).toBeUndefined();
    expect(markOf(undefined, 0, 3)).toBeUndefined();
  });
});
