/**
 * What the fan chart draws (10-frontend §2, Apache ECharts): the recorded history, the forecast's median and its
 * range (lowest to highest quantile), and seasonal naive. Pure, so it is tested without a canvas.
 */
import type { Chart } from "./api";

export interface ChartRow {
  period: string;
  history: number | null;
  forecast: number | null;
  low: number | null;
  high: number | null;
  benchmark: number | null;
}

/** One row per period, history first: what the chart draws and the accessible table lists. */
export function chartRows(chart: Chart): ChartRow[] {
  const rows: ChartRow[] = chart.history.map((period) => ({
    period: period.period_start,
    history: period.value,
    forecast: null,
    low: null,
    high: null,
    benchmark: null,
  }));
  const benchmark = new Map(
    chart.seasonal_naive.map((period) => [period.period_start, period.value]),
  );
  for (const point of chart.forecast) {
    const levels = point.quantiles;
    rows.push({
      period: point.period_start,
      history: null,
      forecast: point.forecast,
      low: levels.length > 0 ? (levels[0]?.value ?? null) : null,
      high: levels.length > 0 ? (levels[levels.length - 1]?.value ?? null) : null,
      benchmark: benchmark.get(point.period_start) ?? null,
    });
  }
  return rows;
}

export interface ChartLabels {
  history: string;
  forecast: string;
  range: string;
  benchmark: string;
}

export interface ChartColors {
  history: string;
  forecast: string;
  benchmark: string;
  text: string;
  line: string;
}

/** The ECharts option: the range is a band stacked on its lower edge. */
export function chartOption(
  rows: ChartRow[],
  labels: ChartLabels,
  colors: ChartColors,
  format: (value: number) => string,
) {
  const periods = rows.map((row) => row.period);
  const band = rows.map((row) =>
    row.low === null || row.high === null ? null : row.high - row.low,
  );
  return {
    animation: false,
    textStyle: { color: colors.text },
    tooltip: {
      trigger: "axis",
      // The band's series holds high − low: the tooltip names the edges instead.
      formatter: (params: { dataIndex: number }[]) =>
        tooltip(rows[params[0]?.dataIndex ?? -1], labels, format),
    },
    legend: {
      data: [labels.history, labels.forecast, labels.range, labels.benchmark],
      textStyle: { color: colors.text },
    },
    grid: { left: 48, right: 16, top: 40, bottom: 32 },
    xAxis: { type: "category", data: periods, axisLine: { lineStyle: { color: colors.line } } },
    yAxis: { type: "value", min: 0, splitLine: { lineStyle: { color: colors.line } } },
    series: [
      {
        name: labels.history,
        type: "line",
        data: rows.map((row) => row.history),
        showSymbol: false,
        color: colors.history,
      },
      {
        name: "low",
        type: "line",
        data: rows.map((row) => row.low),
        stack: "range",
        lineStyle: { opacity: 0 },
        showSymbol: false,
        silent: true,
        tooltip: { show: false },
      },
      {
        name: labels.range,
        type: "line",
        data: band,
        stack: "range",
        lineStyle: { opacity: 0 },
        showSymbol: false,
        areaStyle: { color: colors.forecast, opacity: 0.2 },
        color: colors.forecast,
      },
      {
        name: labels.forecast,
        type: "line",
        data: rows.map((row) => row.forecast),
        showSymbol: false,
        color: colors.forecast,
      },
      {
        name: labels.benchmark,
        type: "line",
        data: rows.map((row) => row.benchmark),
        showSymbol: false,
        lineStyle: { type: "dashed" },
        color: colors.benchmark,
      },
    ],
  };
}

function tooltip(
  row: ChartRow | undefined,
  labels: ChartLabels,
  format: (value: number) => string,
): string {
  if (row === undefined) return "";
  const lines = [row.period];
  if (row.history !== null) lines.push(`${labels.history}: ${format(row.history)}`);
  if (row.forecast !== null) lines.push(`${labels.forecast}: ${format(row.forecast)}`);
  if (row.low !== null && row.high !== null)
    lines.push(`${labels.range}: ${format(row.low)} – ${format(row.high)}`);
  if (row.benchmark !== null) lines.push(`${labels.benchmark}: ${format(row.benchmark)}`);
  return lines.map(escape).join("<br/>");
}

function escape(text: string): string {
  return text.replace(/[&<>"']/g, (character) => `&#${String(character.charCodeAt(0))};`);
}
