/** What the screens ask of the console's service: the plans, the tenants, and one tenant's plan. */
import { ApiError, body, type Page } from "@horizon/web-kit/lib";

import type { ConsoleApi, Schemas } from "../../api/client";

export type Plan = Schemas["PlanLimitsOut"];
export type Tenant = Schemas["TenantOut"];
export type TenantDetail = Schemas["TenantDetailOut"];
export type Meter = Schemas["MeterOut"];
export type PlanChange = Schemas["PlanIn"];

/** A tenant as it was read, with the version of its plan. A change names that version, and is refused for another. */
export interface TenantRead {
  tenant: TenantDetail;
  version: string;
}

const PAGE = 50;

export async function listPlans(api: ConsoleApi): Promise<Plan[]> {
  return (await body(api.GET("/console/v1/plans"))).plans;
}

/** Tenants by slug, those whose slug starts with `slug`; all of them for an empty one. */
export function listTenants(api: ConsoleApi, slug: string, cursor?: string): Promise<Page<Tenant>> {
  const query = { limit: PAGE, ...(slug === "" ? {} : { slug }), ...(cursor ? { cursor } : {}) };
  return body(api.GET("/console/v1/tenants", { params: { query } }));
}

export async function readTenant(api: ConsoleApi, id: string): Promise<TenantRead> {
  const call = api.GET("/console/v1/tenants/{tenant_id}", { params: { path: { tenant_id: id } } });
  const { tenant, version } = await body(
    call.then(({ data, error, response }) => ({
      data: data && { tenant: data, version: response.headers.get("etag") },
      error,
    })),
  );
  if (version === null) throw new ApiError("unexpected"); // without it no change could be made safely
  return { tenant, version };
}

/** Changes the plan and limits of the tenant that was read at `version`; refused when somebody changed it since. */
export async function changePlan(
  api: ConsoleApi,
  id: string,
  version: string,
  change: PlanChange,
): Promise<void> {
  await body(
    api.PUT("/console/v1/tenants/{tenant_id}/plan", {
      params: { path: { tenant_id: id }, header: { "If-Match": version } },
      body: change,
    }),
  );
}
