/** The whole console for tests: a Keycloak and the console's service behind `fetch`. Every tenant is synthetic. */
import { render } from "@testing-library/react";
import { ISSUER, fakeProvider, type FakeProvider } from "@horizon/web-kit/testing";
import type { Session } from "@horizon/web-kit/session";

import { App } from "../app/App";
import { consoleSession } from "../auth/session";
import type { Flag, PlatformDecision } from "../features/flags/api";
import { heldAfter } from "../features/flags/words";
import type { TenantRequest, Wanted } from "../features/tenant-requests/api";
import type { Plan, PlanChange, Tenant, TenantDetail } from "../features/tenants/api";
import { catalogues } from "../i18n/locales";

export const ptBR = catalogues["pt-BR"];
export const ACME = "9a1b2c3d-0000-4000-8000-000000000001";

export const PLANS: Plan[] = [
  { plan: "essencial", active_series_limit: 5_000, planner_seats_limit: 3 },
  { plan: "profissional", active_series_limit: 50_000, planner_seats_limit: 10 },
  { plan: "enterprise", active_series_limit: 250_000, planner_seats_limit: 30 },
];

/** What a tenant that is on Profissional, with 12 seats, pays for. */
export const PROFISSIONAL: PlanChange = {
  plan: "profissional",
  active_series_limit: null,
  planner_seats_limit: 12,
};

/** A flag that the tenant may choose, and that nobody decided yet. */
export function flag(key: string, over: Partial<Flag> = {}): Flag {
  const said = { environment: false, tenant: null, platform: null, ...over };
  return {
    key,
    description: `what ${key} switches`,
    expires: "2027-03-31",
    tenant_choice: true,
    version: "none",
    ...said,
    ...heldAfter(said, said.platform),
  };
}

/** A request for a tenant that was just recorded. */
export function request(over: Partial<TenantRequest> = {}): TenantRequest {
  const now = new Date().toISOString();
  return {
    id: "9a1b2c3d-0000-4000-8000-0000000000aa",
    slug: "globex",
    name: "Globex",
    requested_by: "platform-admin-1",
    requested_at: now,
    state: "waiting",
    reason: null,
    attempts: 0,
    next_attempt_at: now,
    ended_at: null,
    late: false,
    tenant_id: null,
    repeated_by: null,
    ...over,
  };
}

export function problem(status: number, code: string): Response {
  return Response.json({ code, status }, { status });
}

/** The console's service: it keeps a plan and its version, and refuses a change made from another version. */
export class FakeService {
  tenants: Tenant[] = [
    {
      id: ACME,
      slug: "acme",
      name: "Acme Foods",
      status: "active",
      created_at: "2026-11-05T12:00:00Z",
    },
  ];
  plan: PlanChange | undefined = PROFISSIONAL;
  frozenYears: number | null = null;
  version = 1;
  peaks = { active_series: 42_000, planner_seats: 8 };
  /** Requests as `GET /console/v1/tenants?slug=ac`. */
  readonly asked: string[] = [];
  /** Changes that were sent: the version they named and what they asked for. */
  readonly sent: { version: string | null; change: PlanChange }[] = [];
  requests: TenantRequest[] = [];
  /** Tenants that were asked for. */
  readonly wanted: Wanted[] = [];
  flags: Flag[] = [];
  /** Decisions on flags that were sent: the flag, the version they named and what they asked for. */
  readonly decided: { key: string; version: string | null; enabled: PlatformDecision }[] = [];
  /** Answers in the place of the service, for the next requests that it says something about. */
  instead: (request: Request) => Response | Promise<Response> | undefined = () => undefined;

  /** What somebody else does to the plan. */
  changeByOther(plan: PlanChange): void {
    this.plan = plan;
    this.version += 1;
  }

  /** What somebody else decides of a flag. */
  decideByOther(key: string, platform: PlatformDecision): void {
    this.flags = this.flags.map((one) =>
      one.key === key
        ? {
            ...one,
            platform,
            ...heldAfter(one, platform),
            version: String(one.version === "none" ? 1 : Number(one.version) + 1),
          }
        : one,
    );
  }

  private async answerFlags(request: Request, pathname: string): Promise<Response> {
    const key = pathname.split("/feature-flags/")[1];
    const version = request.headers.get("if-match");
    const wanted =
      key === undefined
        ? undefined
        : ((await request.clone().json()) as { enabled: PlatformDecision }).enabled;
    if (key !== undefined && wanted !== undefined)
      this.decided.push({ key, version, enabled: wanted });
    const other = this.instead(request);
    if (other !== undefined) return other;
    if (key === undefined || wanted === undefined) return Response.json({ flags: this.flags });
    const found = this.flags.find((one) => one.key === key);
    if (found === undefined) return problem(404, "flag_not_found");
    if (version !== `"${found.version}"`) return problem(412, "precondition_failed");
    this.decideByOther(key, wanted);
    return Response.json(this.flags.find((one) => one.key === key));
  }

  readonly answer = async (request: Request): Promise<Response> => {
    const { pathname, search } = new URL(request.url);
    this.asked.push(`${request.method} ${pathname}${search}`);
    if (pathname.startsWith("/console/v1/tenant-requests")) return this.answerRequests(request);
    if (pathname.includes("/feature-flags")) return this.answerFlags(request, pathname);
    const put = request.method === "PUT" ? ((await request.clone().json()) as PlanChange) : null;
    if (put !== null) this.sent.push({ version: request.headers.get("if-match"), change: put });
    const other = this.instead(request);
    if (other !== undefined) return other;
    if (pathname === "/console/v1/plans") return Response.json({ plans: PLANS });
    if (pathname === "/console/v1/tenants") {
      const slug = new URLSearchParams(search).get("slug") ?? "";
      const items = this.tenants.filter((tenant) => tenant.slug.startsWith(slug));
      return Response.json({ items, next_cursor: null });
    }
    const tenant = this.tenants.find(({ id }) => pathname.includes(id));
    if (tenant === undefined) return problem(404, "tenant_not_found");
    if (pathname.endsWith("/support-accesses"))
      return Response.json({ items: [], next_cursor: null });
    if (put !== null) {
      if (request.headers.get("if-match") !== this.etag) return problem(412, "precondition_failed");
      this.changeByOther(put);
      return Response.json({}, { headers: { ETag: this.etag } });
    }
    return Response.json(this.detail(tenant), { headers: { ETag: this.etag } });
  };

  private async answerRequests(asked: Request): Promise<Response> {
    const isNew = asked.method === "POST";
    const wanted = isNew ? ((await asked.clone().json()) as Wanted) : undefined;
    if (wanted !== undefined) this.wanted.push(wanted);
    const other = this.instead(asked);
    if (other !== undefined) return other;
    if (wanted !== undefined) {
      const id = `9a1b2c3d-0000-4000-8000-${String(this.requests.length).padStart(12, "0")}`;
      const made = request({ id, ...wanted });
      this.requests = [made, ...this.requests];
      return Response.json(made, { status: 202 });
    }
    const id = new URL(asked.url).pathname.split("/tenant-requests/")[1];
    if (id === undefined) return Response.json({ items: this.requests, next_cursor: null });
    const found = this.requests.find((one) => one.id === id);
    return found === undefined ? problem(404, "tenant_request_not_found") : Response.json(found);
  }

  private get etag(): string {
    return `"v${String(this.version)}"`;
  }

  private detail(tenant: Tenant): TenantDetail {
    const plan = this.plan;
    const own = PLANS.find((one) => one.plan === plan?.plan);
    const limits = {
      active_series: plan?.active_series_limit ?? own?.active_series_limit ?? null,
      planner_seats: plan?.planner_seats_limit ?? own?.planner_seats_limit ?? null,
    };
    return {
      ...tenant,
      plan:
        plan === undefined
          ? null
          : {
              ...plan,
              since: "2026-11-06T12:00:00Z",
              frozen_plan_years: this.frozenYears,
            },
      month: "2026-12",
      usage: [
        {
          meter: "active_series",
          peak: this.peaks.active_series,
          limit: limits.active_series,
          state: "warning",
        },
        {
          meter: "planner_seats",
          peak: this.peaks.planner_seats,
          limit: limits.planner_seats,
          state: "ok",
        },
        { meter: "storage_bytes", peak: 1_500_000_000, limit: null, state: "ok" },
      ],
    };
  }
}

export interface Opened {
  provider: FakeProvider;
  service: FakeService;
  session: Session;
  /** Addresses the app left for, and forms it posted. */
  left: string[];
  posted: string[];
}

export function world(service = new FakeService()): Opened {
  const provider = fakeProvider("horizon-console-web");
  provider.organizations = []; // the platform's realm has none
  provider.api = service.answer;
  const left: string[] = [];
  const posted: string[] = [];
  const session = consoleSession({
    config: () => Promise.resolve({ issuer: ISSUER }),
    open: (url) => left.push(url),
    post: (url) => posted.push(url),
  });
  return { provider, service, session, left, posted };
}

/** Opens the console at `path`, for a person who has just signed in. */
export async function openConsole(path: string, service = new FakeService()): Promise<Opened> {
  const opened = world(service);
  await opened.session.signIn({ returnTo: path });
  await opened.session.complete(opened.provider.follow(opened.left.pop() ?? ""));
  window.history.replaceState(null, "", path);
  render(<App session={opened.session} />);
  return opened;
}
