/** The calls of the inventory health screen, through the client generated from `api/openapi.yaml`. */
import type { components } from "@horizon/api-client-ts";
import { body, type Page } from "@horizon/web-kit/lib";

import { api } from "../../api/client";
import { currentByScope } from "../../lib/runs";
import type { Picked, View } from "./view";

type Schemas = components["schemas"];
export type Run = Schemas["RunOut"];
export type Balances = Schemas["StockBalancesOut"];
export type Counts = Schemas["HealthCountsOut"];
export type Group = Schemas["HealthGroupOut"];
export type ItemLocation = Schemas["ItemLocationHealthOut"];
export type StockState = Schemas["StockState"];

const PAGE = 50;
const RUNS = 1000; // the most that one request reads

/** Each scope's published run, by scope. */
export async function publishedRuns(): Promise<Run[]> {
  const query = { status: "completed", limit: RUNS } as const;
  return currentByScope((await body(api.GET("/v1/forecast-runs", { params: { query } }))).items);
}

/** A group, with what its page says of all of them. */
export interface GroupRow {
  group: Group;
  total: Counts;
  balances: Balances;
}

export async function listGroups(
  runId: string,
  { by, segment, location }: View,
  cursor?: string,
): Promise<Page<GroupRow>> {
  const { items, total, balances, next_cursor } = await body(
    api.GET("/v1/forecast-runs/{run_id}/inventory-health", {
      params: {
        path: { run_id: runId },
        query: { by: by ?? "segment", segment, location_code: location, limit: PAGE, cursor },
      },
    }),
  );
  return { items: items.map((group) => ({ group, total, balances })), next_cursor };
}

/** An item-location, with the balances that its page was made from. */
export interface ItemRow {
  row: ItemLocation;
  balances: Balances;
}

/** The item-locations behind a count, or those of an item, the worst first. */
export async function listItemLocations(
  runId: string,
  { state, segment, location, item }: Picked,
  cursor?: string,
): Promise<Page<ItemRow>> {
  const { items, balances, next_cursor } = await body(
    api.GET("/v1/forecast-runs/{run_id}/inventory-health/item-locations", {
      params: {
        path: { run_id: runId },
        query: { state, segment, location_code: location, item_code: item, limit: PAGE, cursor },
      },
    }),
  );
  return { items: items.map((row) => ({ row, balances })), next_cursor };
}
