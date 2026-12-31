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
export type SupportPlanVersion = Schemas["SupportPlanVersionOut"];
export type SupportSchedule = Schemas["SupportScheduleOut"];
export type SupportSettings = Schemas["SupportSettingsOut"];
export type SupportAgent = Schemas["SupportAgentOut"];
export type SupportMapping = Schemas["SupportMappingOut"];
export type SupportMappingVersion = Schemas["SupportMappingVersionOut"];
export type SupportWebhook = Schemas["SupportWebhookOut"];
export type SupportDelivery = Schemas["SupportDeliveryOut"];
export type SupportCodes = Schemas["SupportCodes"];
export type SupportSeriesFound = Schemas["SupportSeriesFoundOut"];
export type SupportSeries = Schemas["SupportSeriesOut"];
export type SupportPlanNumbers = Schemas["SupportPlanNumbersOut"];

/** What names a series, in the order of the service. A grain without one of them leaves it empty. */
export const CODES = [
  "item_code",
  "location_code",
  "customer_code",
  "channel_code",
  "demand_type",
] as const satisfies readonly (keyof SupportCodes)[];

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

export function lookAtPlans(
  api: ConsoleApi,
  key: AccessKey,
  cursor?: string,
): Promise<Page<SupportPlanVersion>> {
  return body(
    api.GET("/console/v1/tenants/{tenant_id}/support-accesses/{access_id}/plan-versions", {
      params: { path: of(key), query: query(cursor) },
    }),
  );
}

export function lookAtSchedules(
  api: ConsoleApi,
  key: AccessKey,
  cursor?: string,
): Promise<Page<SupportSchedule>> {
  return body(
    api.GET("/console/v1/tenants/{tenant_id}/support-accesses/{access_id}/forecast-schedules", {
      params: { path: of(key), query: query(cursor) },
    }),
  );
}

export function lookAtAgents(
  api: ConsoleApi,
  key: AccessKey,
  cursor?: string,
): Promise<Page<SupportAgent>> {
  return body(
    api.GET("/console/v1/tenants/{tenant_id}/support-accesses/{access_id}/agents", {
      params: { path: of(key), query: query(cursor) },
    }),
  );
}

export function lookAtMappings(
  api: ConsoleApi,
  key: AccessKey,
  cursor?: string,
): Promise<Page<SupportMapping>> {
  return body(
    api.GET("/console/v1/tenants/{tenant_id}/support-accesses/{access_id}/source-mappings", {
      params: { path: of(key), query: query(cursor) },
    }),
  );
}

export function lookAtWebhooks(
  api: ConsoleApi,
  key: AccessKey,
  cursor?: string,
): Promise<Page<SupportWebhook>> {
  return body(
    api.GET("/console/v1/tenants/{tenant_id}/support-accesses/{access_id}/webhooks", {
      params: { path: of(key), query: query(cursor) },
    }),
  );
}

export function lookAtDeliveries(
  api: ConsoleApi,
  key: AccessKey,
  cursor?: string,
): Promise<Page<SupportDelivery>> {
  return body(
    api.GET("/console/v1/tenants/{tenant_id}/support-accesses/{access_id}/webhook-deliveries", {
      params: { path: of(key), query: query(cursor) },
    }),
  );
}

export function lookAtSettings(api: ConsoleApi, key: AccessKey): Promise<SupportSettings> {
  return body(
    api.GET("/console/v1/tenants/{tenant_id}/support-accesses/{access_id}/settings", {
      params: { path: of(key) },
    }),
  );
}

const VERSIONS = 5; // of a mapping at a time: each has its whole definition

export function lookAtVersions(
  api: ConsoleApi,
  key: AccessKey,
  mappingId: string,
  cursor?: string,
): Promise<Page<SupportMappingVersion>> {
  return body(
    api.GET(
      "/console/v1/tenants/{tenant_id}/support-accesses/{access_id}/source-mappings/{mapping_id}/versions",
      {
        params: {
          path: { ...of(key), mapping_id: mappingId },
          query: { ...query(cursor), limit: VERSIONS },
        },
      },
    ),
  );
}

/** The id of the series with these codes. They go in the body: a log would keep an address. */
export function findSeries(
  api: ConsoleApi,
  key: AccessKey,
  runId: string,
  codes: SupportCodes,
): Promise<SupportSeriesFound> {
  return body(
    api.POST(
      "/console/v1/tenants/{tenant_id}/support-accesses/{access_id}/forecast-runs/{run_id}/series:find",
      { params: { path: { ...of(key), run_id: runId } }, body: codes },
    ),
  );
}

/** One series, or with `before` the page of its history that ends before that day. */
export function lookAtSeries(
  api: ConsoleApi,
  key: AccessKey,
  runId: string,
  seriesId: string,
  before?: string,
): Promise<SupportSeries> {
  return body(
    api.GET(
      "/console/v1/tenants/{tenant_id}/support-accesses/{access_id}/forecast-runs/{run_id}/series/{series_id}",
      {
        params: {
          path: { ...of(key), run_id: runId, series_id: seriesId },
          query: before === undefined ? {} : { before },
        },
      },
    ),
  );
}

/** The rows of a plan: of one item, or of an item and those after it. */
export function lookAtPlanNumbers(
  api: ConsoleApi,
  key: AccessKey,
  versionId: string,
  { item, only }: { item: string; only: boolean },
  cursor?: string,
): Promise<SupportPlanNumbers> {
  const from = item === "" ? {} : only ? { item_code: item } : { from_item: item };
  return body(
    api.POST(
      "/console/v1/tenants/{tenant_id}/support-accesses/{access_id}/plan-versions/{version_id}/numbers:query",
      {
        params: { path: { ...of(key), version_id: versionId } },
        body: { limit: PAGE, ...from, ...(cursor === undefined ? {} : { cursor }) },
      },
    ),
  );
}

/** The words for a problem code of these calls. */
export function supportError(code: string): MessageId {
  return known("support.error", code) ?? known("error", code) ?? "support.error.generic";
}
