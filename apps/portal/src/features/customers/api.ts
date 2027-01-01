/** What the pages ask about the customers that let the person in, and what each sent. */
import { ApiError, body } from "@horizon/web-kit/lib";

import type { PortalApi, Schemas } from "../../api/client";

export type Customer = Schemas["CustomerOut"];
export type Forecast = Schemas["ForecastOut"];

export async function listCustomers(api: PortalApi): Promise<Customer[]> {
  return (await body(api.GET("/portal/v1/customers"))).customers;
}

/** One of them. Who is not on the list, or no longer, is no customer of this person. */
export async function readCustomer(api: PortalApi, id: string): Promise<Customer> {
  const found = (await listCustomers(api)).find((one) => one.tenant_id === id);
  if (found === undefined) throw new ApiError("supplier_access_not_found");
  return found;
}

export async function acceptInvitation(api: PortalApi, id: string): Promise<void> {
  const call = api.POST("/portal/v1/customers/{tenant_id}:accept", {
    params: { path: { tenant_id: id } },
  });
  await body(call.then(({ error, response }) => ({ data: response.ok || undefined, error })));
}

/** A customer, with what it sent once its invitation is accepted. */
export async function readSent(
  api: PortalApi,
  id: string,
): Promise<{ customer: Customer; forecasts: Forecast[] }> {
  const customer = await readCustomer(api, id);
  if (!customer.accepted) return { customer, forecasts: [] };
  const params = { path: { tenant_id: id } };
  const { forecasts } = await body(
    api.GET("/portal/v1/customers/{tenant_id}/forecasts", { params }),
  );
  return { customer, forecasts };
}
