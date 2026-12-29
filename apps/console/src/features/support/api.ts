/** What the screens of support access ask of the console's service (ADR-0034). Each look is an entry in the customer's
 * audit log, so nothing here is asked for unless somebody opened it. */
import { body, type Page } from "@horizon/web-kit/lib";

import type { ConsoleApi, Schemas } from "../../api/client";
import { known, type MessageId } from "../../i18n/locales";

export type SupportAccess = Schemas["SupportAccessOut"];
export type SupportRun = Schemas["SupportRunOut"];
export type SupportRunDetail = Schemas["SupportRunDetailOut"];
export type SupportLoad = Schemas["SupportLoadOut"];
export type SupportQuality = Schemas["SupportQualityOut"];

/** An access of a tenant, by their ids. */
export interface AccessKey {
  tenantId: string;
  accessId: string;
}

export const MIN_REASON = 10;
export const MAX_REASON = 500;
export const HOURS = [1, 2, 3, 4] as const;
const PAGE = 50;
const query = (cursor?: string) => ({ limit: PAGE, ...(cursor ? { cursor } : {}) });
const of = ({ tenantId, accessId }: AccessKey) => ({ tenant_id: tenantId, access_id: accessId });

/** Every access that the team asked of the tenant for, the newest first. */
export function listAccesses(
  api: ConsoleApi,
  tenantId: string,
  cursor?: string,
): Promise<Page<SupportAccess>> {
  const params = { path: { tenant_id: tenantId }, query: query(cursor) };
  return body(api.GET("/console/v1/tenants/{tenant_id}/support-accesses", { params }));
}

export function askAccess(
  api: ConsoleApi,
  tenantId: string,
  reason: string,
  hours: number,
): Promise<SupportAccess> {
  return body(
    api.POST("/console/v1/tenants/{tenant_id}/support-accesses", {
      params: { path: { tenant_id: tenantId } },
      body: { reason, hours },
    }),
  );
}

/** How the access is now. It reads nothing of the tenant's. */
export function readAccess(api: ConsoleApi, key: AccessKey): Promise<SupportAccess> {
  return body(
    api.GET("/console/v1/tenants/{tenant_id}/support-accesses/{access_id}", {
      params: { path: of(key) },
    }),
  );
}

/** Takes a request back, or ends an open access. */
export function endAccess(api: ConsoleApi, key: AccessKey): Promise<SupportAccess> {
  return body(
    api.POST("/console/v1/tenants/{tenant_id}/support-accesses/{access_id}:end", {
      params: { path: of(key) },
    }),
  );
}

export function lookAtRuns(
  api: ConsoleApi,
  key: AccessKey,
  cursor?: string,
): Promise<Page<SupportRun>> {
  return body(
    api.GET("/console/v1/tenants/{tenant_id}/support-accesses/{access_id}/forecast-runs", {
      params: { path: of(key), query: query(cursor) },
    }),
  );
}

export function lookAtRun(
  api: ConsoleApi,
  key: AccessKey,
  runId: string,
): Promise<SupportRunDetail> {
  return body(
    api.GET("/console/v1/tenants/{tenant_id}/support-accesses/{access_id}/forecast-runs/{run_id}", {
      params: { path: { ...of(key), run_id: runId } },
    }),
  );
}

export function lookAtLoads(
  api: ConsoleApi,
  key: AccessKey,
  cursor?: string,
): Promise<Page<SupportLoad>> {
  return body(
    api.GET("/console/v1/tenants/{tenant_id}/support-accesses/{access_id}/data-loads", {
      params: { path: of(key), query: query(cursor) },
    }),
  );
}

export function lookAtQuality(
  api: ConsoleApi,
  key: AccessKey,
  batchId: string,
): Promise<SupportQuality> {
  return body(
    api.GET(
      "/console/v1/tenants/{tenant_id}/support-accesses/{access_id}/quality-reports/{batch_id}",
      { params: { path: { ...of(key), batch_id: batchId } } },
    ),
  );
}

/** The words for a problem code of these calls. */
export function supportError(code: string): MessageId {
  return known("support.error", code) ?? known("error", code) ?? "support.error.generic";
}
