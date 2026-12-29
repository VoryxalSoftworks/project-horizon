/** What the screens ask of the console's service about requests for a tenant (issue #550). */
import { body, type Page } from "@horizon/web-kit/lib";

import type { ConsoleApi, Schemas } from "../../api/client";

export type TenantRequest = Schemas["TenantRequestOut"];
export type Reason = NonNullable<TenantRequest["reason"]>;
export type Wanted = Schemas["TenantRequestIn"];

const PAGE = 50;

/** The requests, the newest first. */
export function listRequests(api: ConsoleApi, cursor?: string): Promise<Page<TenantRequest>> {
  const query = { limit: PAGE, ...(cursor ? { cursor } : {}) };
  return body(api.GET("/console/v1/tenant-requests", { params: { query } }));
}

export function readRequest(api: ConsoleApi, id: string): Promise<TenantRequest> {
  const params = { path: { request_id: id } };
  return body(api.GET("/console/v1/tenant-requests/{request_id}", { params }));
}

/** Asks for a tenant. Asking again for the same one is safe: it answers the request that goes on. */
export function requestTenant(api: ConsoleApi, wanted: Wanted): Promise<TenantRequest> {
  return body(api.POST("/console/v1/tenant-requests", { body: wanted }));
}
