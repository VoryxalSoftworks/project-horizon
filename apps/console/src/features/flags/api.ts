/** What the screens ask of the console's service about a tenant's feature flags. */
import { ApiError, body } from "@horizon/web-kit/lib";

import type { ConsoleApi, Schemas } from "../../api/client";

export type Flag = Schemas["FlagOut"];
/** What the platform says of a flag: on, off, or nothing (null), which leaves it to the tenant or the environment. */
export type PlatformDecision = Flag["platform"];

export async function listFlags(api: ConsoleApi, tenantId: string): Promise<Flag[]> {
  const path = { tenant_id: tenantId };
  return (
    await body(api.GET("/console/v1/tenants/{tenant_id}/feature-flags", { params: { path } }))
  ).flags;
}

/** The flag in a list; refused as the service does for one that its version no longer has. */
export function flagIn(flags: readonly Flag[], key: string): Flag {
  const found = flags.find((flag) => flag.key === key);
  if (found === undefined) throw new ApiError("flag_not_found");
  return found;
}

/** Decides the flag that was read; refused when somebody else decided it since. */
export async function decideFlag(
  api: ConsoleApi,
  tenantId: string,
  { key, version }: Flag,
  enabled: PlatformDecision,
): Promise<void> {
  await body(
    api.PUT("/console/v1/tenants/{tenant_id}/feature-flags/{key}", {
      params: {
        path: { tenant_id: tenantId, key },
        header: { "If-Match": `"${version}"` },
      },
      body: { enabled },
    }),
  );
}
