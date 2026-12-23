/** Synthetic answers of the data endpoints, for tests. */
import type {
  Batch,
  Dataset,
  DatasetColumn,
  DemandRow,
  DqReport,
  GrainReadiness,
  SavedMapping,
  SeriesCounts,
  Ticket,
  Upload,
} from "./api";

export const UPLOAD_ID = "01a2a000-0000-7000-8000-000000000001";
export const BATCH_ID = "01a2a000-0000-7000-8000-000000000002";

export const upload: Upload = {
  id: UPLOAD_ID,
  filename: "vendas.csv",
  file_format: "csv",
  size: 10,
  status: "inspected",
  rejection: null,
  header: ["SKU", "Semana", "Quantity"],
  created_at: "2026-12-23T12:00:00Z",
  batch: null,
};

export const batch: Batch = {
  id: BATCH_ID,
  upload_id: UPLOAD_ID,
  dataset: "demand_history",
  contract_version: 1,
  mapping_id: "01a2a000-0000-7000-8000-000000000003",
  mapping_version: 1,
  status: "committed",
  ingest_date: "2026-12-23",
  rows: 1200,
  problems: [],
  created_at: "2026-12-23T12:01:00Z",
  finished_at: null,
  snapshot_id: null,
  waiting_for: [],
};

export function ingestedAs(change: Partial<Batch>): { upload: Upload; batch: Batch } {
  const made = { ...batch, ...change };
  return {
    batch: made,
    upload: { ...upload, batch: { id: made.id, dataset: made.dataset, status: made.status } },
  };
}

function column(
  name: string,
  required = false,
  allowed: string[] = [],
  type: DatasetColumn["type"] = "string",
) {
  return { name, type, required, description: name, allowed };
}

export const demand: Dataset = {
  name: "demand_history",
  version: 1,
  description: "Demand",
  columns: [
    column("period_start", true, [], "date"),
    column("item_code"),
    column("location_code"),
    column("quantity", false, [], "float64"),
    column("observation_state", true, ["observed", "censored", "missing"]),
  ],
  grain: {
    period: "period_start",
    keys: ["item_code", "location_code"],
    required_keys: ["item_code"],
    buckets: ["day", "week", "month"],
  },
};

export const channels: Dataset = {
  name: "channels",
  version: 1,
  description: "Channels",
  columns: [column("channel_code", true), column("name", true)],
  grain: null,
};

export const saved: SavedMapping = {
  id: "01a2a000-0000-7000-8000-000000000003",
  version: 2,
  dataset: "demand_history",
  columns: { period_start: "semana", item_code: "SKU" },
  constants: { observation_state: "observed" },
  options: { date_format: "%b %Y", decimal_separator: "," },
  grain: { keys: ["item_code"], bucket: "week" },
};

export function ticket(change: Partial<Ticket> = {}): Ticket {
  return {
    upload_id: UPLOAD_ID,
    url: "http://store.test/lake/source.csv?signature=x",
    headers: { "Content-Type": "text/csv", "Content-Length": "3", "If-None-Match": "*" },
    expires_at: new Date(Date.now() + 900_000).toISOString(),
    ...change,
  };
}

export const report: DqReport = {
  batch_id: BATCH_ID,
  dataset: "demand_history",
  status: "committed",
  grain: { keys: ["item_code", "location_code"], bucket: "week" },
  rows: 1200,
  findings: [
    { rule: "negative_quantity", severity: "info", column: "quantity", count: 1, first_rows: [3] },
    { rule: "gaps", severity: "warning", column: "period_start", count: 12, first_rows: [] },
  ],
  totals: {
    series: 30,
    series_with_gaps: 2,
    periods: 1212,
    observed: 1190,
    zeros: 7,
    censored: 10,
    missing: 12,
  },
  series_listed: 30,
  created_at: "2026-12-23T12:02:00Z",
};

export function series(code: string): SeriesCounts {
  return {
    keys: { item_code: code, location_code: "SP" },
    first_period: "2026-01-05",
    last_period: "2026-12-14",
    periods: 50,
    observed: 41,
    zeros: 3,
    censored: 2,
    missing: 7,
    longest_gap: 4,
  };
}

export function grain(change: Partial<GrainReadiness> = {}): GrainReadiness {
  return {
    grain: { keys: ["item_code", "location_code"], bucket: "week" },
    snapshot_id: "01a2a000-0000-7000-8000-000000000004",
    version: 1,
    score: 82,
    parts: [
      { name: "history_length", weight: 30, value: 0.75 },
      { name: "coverage", weight: 25, value: null },
    ],
    first_period: "2025-01-06",
    last_period: "2026-12-14",
    series: 30,
    periods: 1212,
    missing: 12,
    items_with_history: 9,
    active_items: 10,
    ...change,
  };
}

export function row(code: string, change: Partial<DemandRow> = {}): DemandRow {
  return {
    keys: { item_code: code, location_code: "SP" },
    period_start: "2026-12-14",
    quantity: 1234.5,
    value: null,
    observation_state: "observed",
    ...change,
  };
}
