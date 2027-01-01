/** What the page of one forecast asks: what it is, and its lines. */
import { body, type Page } from "@horizon/web-kit/lib";

import type { PortalApi, Schemas } from "../../api/client";
import { readCustomer, type Customer, type Forecast } from "../customers/api";

export type Line = Schemas["LineOut"];

/** Lines read at once, which are also the lines drawn at once. */
export const PAGE = 200;

/** Opens a forecast. The customer sees when each person did so for the first time. */
export async function openForecast(
  api: PortalApi,
  customerId: string,
  id: string,
): Promise<{ customer: Customer; forecast: Forecast }> {
  const customer = await readCustomer(api, customerId);
  const params = { path: { tenant_id: customerId, forecast_id: id } };
  const forecast = await body(
    api.GET("/portal/v1/customers/{tenant_id}/forecasts/{forecast_id}", { params }),
  );
  return { customer, forecast };
}

export function listLines(
  api: PortalApi,
  customerId: string,
  id: string,
  cursor?: string,
): Promise<Page<Line>> {
  const params = {
    path: { tenant_id: customerId, forecast_id: id },
    query: { limit: PAGE, ...(cursor === undefined ? {} : { cursor }) },
  };
  return body(
    api.GET("/portal/v1/customers/{tenant_id}/forecasts/{forecast_id}/lines", { params }),
  );
}
