import type { Chart, RunReview } from "./api";

export const RUN_ID = "0c798fbf-ef09-4423-b3b8-986b84380a80";

export const run: RunReview = {
  id: RUN_ID,
  scope: "default",
  status: "completed",
  snapshot_id: "6f2a1c9e-1111-4222-8333-944455556666",
  inventory_snapshot_id: null,
  as_of: "2026-12-14",
  horizon: 2,
  configuration_sha256: "ab".repeat(32),
  compared_run_id: null,
  pins: [],
  created_at: "2026-12-13T10:00:00Z",
  finished_at: "2026-12-13T10:05:00Z",
  error_code: null,
  published_at: "2026-12-13T10:06:00Z",
  accuracy: {
    lag_first: 1,
    lag_last: 4,
    series: 3,
    wape: 0.214,
    bias: -0.031,
    seasonal_naive_wape: 0.35,
    seasonal_naive_bias: 0.05,
  },
  projected: true,
};

export const chart: Chart = {
  series: {
    series_id: "18446744073709551615",
    item_code: "A",
    location_code: "SP",
    customer_code: "",
    channel_code: "",
    demand_type: "sales",
  },
  history: [
    { period_start: "2026-11-30", value: 10 },
    { period_start: "2026-12-07", value: null },
  ],
  forecast: [
    {
      period_start: "2026-12-14",
      lag: 1,
      model: "ets",
      forecast: 12,
      quantiles: [
        { level: 0.1, value: 8 },
        { level: 0.9, value: 15 },
      ],
    },
    { period_start: "2026-12-21", lag: 2, model: "ets", forecast: 11, quantiles: [] },
  ],
  seasonal_naive: [
    { period_start: "2026-12-14", value: 10 },
    { period_start: "2026-12-21", value: 10 },
  ],
};
