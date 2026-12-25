import { describe, expect, it } from "vitest";

import {
  between,
  firstPeriods,
  later,
  requestOf,
  setupOf,
  startOf,
  today,
  type Bucket,
} from "./newRun";

const weekly = { bucket: "week", first: "2024-12-02", last: "2026-12-14" } as const;

describe("periods", () => {
  it.each<[Bucket, string, string]>([
    ["day", "2026-12-24", "2026-12-24"],
    ["week", "2026-12-24", "2026-12-21"],
    ["week", "2026-12-21", "2026-12-21"], // a Monday
    ["week", "2027-01-03", "2026-12-28"], // a Sunday, over the year
    ["month", "2026-12-24", "2026-12-01"],
  ])("a %s with %s starts on %s", (bucket, day, start) => {
    expect(startOf(day, bucket)).toBe(start);
  });

  it.each<[Bucket, string, number, string]>([
    ["day", "2028-02-28", 2, "2028-03-01"], // a leap year
    ["week", "2026-12-28", 1, "2027-01-04"],
    ["month", "2026-11-01", 3, "2027-02-01"],
  ])("counts %s from %s", (bucket, start, count, end) => {
    expect(later(start, count, bucket)).toBe(end);
    expect(between(start, end, bucket)).toBe(count);
  });

  it("takes the day where the user is", () => {
    expect(today(new Date(2026, 11, 31, 23, 59))).toBe("2026-12-31");
  });
});

describe("the first period", () => {
  it.each<[string, string, string[]]>([
    ["right after data that is up to date", "2026-12-24", ["2026-12-21"]],
    ["the current one, when the data already has a part of it", "2026-12-17", ["2026-12-14"]],
    ["the current one too, when the data is older", "2027-01-07", ["2026-12-21", "2027-01-04"]],
    ["the current one up to a gap of 4 weeks", "2027-01-18", ["2026-12-21", "2027-01-18"]],
    ["only after the data, when a longer gap would hide the error", "2027-01-25", ["2026-12-21"]],
  ])("is %s", (_, day, offered) => {
    expect(firstPeriods(weekly, day)).toEqual(offered);
  });
});

describe("the tests of a run", () => {
  const asOf = "2026-12-21";
  const since = (periods: number, bucket: Bucket, end = asOf) =>
    setupOf({ bucket, first: later(end, -periods, bucket), last: "" }, end);

  it.each<[Bucket, string, number, number, number]>([
    // the least history for 4 tests, for 1, and the most used
    ["week", asOf, 66, 27, 260],
    ["month", "2026-12-01", 16, 7, 60],
    ["day", asOf, 141, 57, 1825],
  ])("fit the history of a %s", (bucket, end, four, one, most) => {
    expect(since(four, bucket, end)).toEqual({ window: four, tests: 4 });
    expect(since(four - 1, bucket, end)).toEqual({ window: four - 1, tests: 3 });
    expect(since(one, bucket, end)).toEqual({ window: one, tests: 1 });
    expect(since(one - 1, bucket, end)).toEqual({ lacking: 1 });
    expect(since(0, bucket, end)).toEqual({ lacking: one });
    expect(since(most + 5, bucket, end)).toEqual({ window: most, tests: 4 });
  });

  it("are what the API gets", () => {
    expect(requestOf("s1", "week", asOf, 52, { window: 107, tests: 4 })).toEqual({
      snapshot_id: "s1",
      scope: "default",
      as_of: asOf,
      horizon: 52,
      window: 107,
      backtest: { horizon: 13, step: 13, decision_lag: [5, 13], origins: 4 },
    });
  });
});
