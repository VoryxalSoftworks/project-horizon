import { describe, expect, it } from "vitest";

import { chartOption, chartRows } from "./chart";
import { chart } from "./fixtures";

const labels = {
  history: "History",
  forecast: "Forecast",
  range: "Range",
  benchmark: "Seasonal naive",
};
const colors = { history: "a", forecast: "b", benchmark: "c", text: "d", line: "e" };

describe("the fan chart", () => {
  it("draws history, then the forecast with its range and seasonal naive", () => {
    expect(chartRows(chart)).toEqual([
      { period: "2026-11-30", history: 10, forecast: null, low: null, high: null, benchmark: null },
      {
        period: "2026-12-07",
        history: null,
        forecast: null,
        low: null,
        high: null,
        benchmark: null,
      },
      { period: "2026-12-14", history: null, forecast: 12, low: 8, high: 15, benchmark: 10 },
      { period: "2026-12-21", history: null, forecast: 11, low: null, high: null, benchmark: 10 },
    ]);
  });

  it("stacks the range on its lower edge and names the edges in the tooltip", () => {
    const rows = chartRows(chart);
    const option = chartOption(rows, labels, colors, String);
    const band = option.series.find((series) => series.name === "Range");

    expect(band?.data).toEqual([null, null, 7, null]);
    expect(option.tooltip.formatter([{ dataIndex: 2 }])).toBe(
      "2026-12-14<br/>Forecast: 12<br/>Range: 8 – 15<br/>Seasonal naive: 10",
    );
  });

  it("escapes what it shows in the tooltip", () => {
    const option = chartOption(chartRows(chart), { ...labels, history: "<b>" }, colors, String);

    expect(option.tooltip.formatter([{ dataIndex: 0 }])).toBe("2026-11-30<br/>&#60;b&#62;: 10");
  });
});
