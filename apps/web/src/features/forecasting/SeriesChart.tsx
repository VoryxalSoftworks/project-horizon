import { LineChart } from "echarts/charts";
import { GridComponent, LegendComponent, TooltipComponent } from "echarts/components";
import * as echarts from "echarts/core";
import { SVGRenderer } from "echarts/renderers";
import { useEffect, useId, useMemo, useRef } from "react";
import { useIntl } from "react-intl";
import { useFormat } from "@horizon/web-kit/lib";

import type { Chart } from "./api";
import { chartOption, chartRows, type ChartColors } from "./chart";

echarts.use([LineChart, GridComponent, LegendComponent, TooltipComponent, SVGRenderer]);

function tokenColors(element: HTMLElement): ChartColors {
  const style = getComputedStyle(element);
  // The theme's tokens (tokens.css): ECharts draws in SVG and cannot read CSS variables itself.
  const token = (name: string) => style.getPropertyValue(name).trim() || "currentColor";
  return {
    history: token("--hz-fg"),
    forecast: token("--hz-accent"),
    benchmark: token("--hz-fg-muted"),
    text: token("--hz-fg"),
    line: token("--hz-line-subtle"),
  };
}

/** The fan chart of one series, with the same numbers in a table for screen readers and keyboard users. */
export function SeriesChart({ chart }: { chart: Chart }) {
  const intl = useIntl();
  const { number } = useFormat();
  const canvas = useRef<HTMLDivElement>(null);
  const summaryId = useId();
  const rows = useMemo(() => chartRows(chart), [chart]);
  const labels = useMemo(
    () => ({
      history: intl.formatMessage({ id: "review.chart.history" }),
      forecast: intl.formatMessage({ id: "review.chart.forecast" }),
      range: intl.formatMessage({ id: "review.chart.range" }),
      benchmark: intl.formatMessage({ id: "review.chart.benchmark" }),
    }),
    [intl],
  );

  useEffect(() => {
    const element = canvas.current;
    if (element === null) return;
    const instance = echarts.init(element, undefined, { renderer: "svg" });
    const draw = () => {
      instance.setOption(chartOption(rows, labels, tokenColors(element), (value) => number(value)));
    };
    draw();
    const resize = () => {
      instance.resize();
    };
    // The container, not only the window, changes size (the sidebar, the layout's columns).
    const box = typeof ResizeObserver === "undefined" ? undefined : new ResizeObserver(resize);
    box?.observe(element);
    const themes = new MutationObserver(draw); // the theme toggle changes `data-theme` on <html>
    themes.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    window.addEventListener("resize", resize);
    return () => {
      themes.disconnect();
      box?.disconnect();
      window.removeEventListener("resize", resize);
      instance.dispose();
    };
  }, [rows, labels, number]);

  const show = (value: number | null) => (value === null ? "–" : number(value));
  return (
    <figure className="flex flex-col gap-3" aria-describedby={summaryId}>
      <div ref={canvas} className="h-80 w-full" aria-hidden="true" data-testid="series-chart" />
      <figcaption id={summaryId} className="text-sm text-fg-muted">
        {intl.formatMessage(
          { id: "review.chart.summary" },
          { history: chart.history.length, forecast: chart.forecast.length },
        )}
      </figcaption>
      <details>
        <summary className="cursor-pointer text-sm">
          {intl.formatMessage({ id: "review.chart.table" })}
        </summary>
        <div className="max-h-80 overflow-auto">
          <table className="w-full text-sm">
            <thead>
              <tr>
                <th scope="col">{intl.formatMessage({ id: "review.chart.period" })}</th>
                <th scope="col">{labels.history}</th>
                <th scope="col">{labels.forecast}</th>
                <th scope="col">{labels.range}</th>
                <th scope="col">{labels.benchmark}</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr key={row.period}>
                  <th scope="row" className="font-normal">
                    {row.period}
                  </th>
                  <td>{show(row.history)}</td>
                  <td>{show(row.forecast)}</td>
                  <td>
                    {row.low === null || row.high === null
                      ? "–"
                      : `${number(row.low)} – ${number(row.high)}`}
                  </td>
                  <td>{show(row.benchmark)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </figure>
  );
}
