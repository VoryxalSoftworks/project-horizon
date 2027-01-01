/** The whole portal for tests: a Keycloak and the portal's service behind `fetch`. Every name and number is synthetic. */
import { render } from "@testing-library/react";
import { ISSUER, fakeProvider, type FakeProvider } from "@horizon/web-kit/testing";
import type { Session } from "@horizon/web-kit/session";

import { App } from "../app/App";
import { portalSession } from "../auth/session";
import type { Customer, Forecast } from "../features/customers/api";
import type { Line } from "../features/forecasts/api";
import { catalogues } from "../i18n/locales";

export const ptBR = catalogues["pt-BR"];
export const ACME = "9a1b2c3d-0000-4000-8000-000000000001";
export const GLOBEX = "9a1b2c3d-0000-4000-8000-000000000002";
export const WEEKLY = "9a1b2c3d-0000-4000-8000-0000000000f1";

export function customer(over: Partial<Customer> = {}): Customer {
  return {
    tenant_id: ACME,
    customer: "Acme Foods",
    supplier: "Synthetic Packaging",
    accepted: true,
    answer_by: "2027-01-20T12:00:00Z",
    ends_at: "2027-07-01T12:00:00Z",
    ...over,
  };
}

/** The invitation of a second customer. */
export const INVITATION = customer({ tenant_id: GLOBEX, customer: "Globex", accepted: false });

export function forecast(over: Partial<Forecast> = {}): Forecast {
  return {
    id: WEEKLY,
    name: "Embalagens por semana",
    by_location: false,
    periods: ["2027-01-04", "2027-01-11"],
    until: "2027-01-18",
    lines: 450,
    plan_published_at: "2027-01-02T12:00:00Z",
    sent_at: "2027-01-03T12:00:00Z",
    ...over,
  };
}

export function line(place: number, over: Partial<Line> = {}): Line {
  return {
    place,
    item_code: `ITEM-${String(place)}`,
    own_code: null,
    description: `Caixa ${String(place)}`,
    unit: "CX",
    location_code: null,
    location_name: null,
    quantities: [place, 1234.5],
    ...over,
  };
}

export function problem(status: number, code: string): Response {
  return Response.json({ code, status }, { status });
}

/** The portal's service, for a person whom `customers` let in. */
export class FakeService {
  customers: Customer[] = [customer()];
  forecasts: Forecast[] = [forecast()];
  /** Every line of the one forecast. Empty: it was replaced or withdrawn. */
  lines: Line[] = Array.from({ length: 450 }, (_, index) => line(index + 1));
  /** Requests as `GET /portal/v1/customers`. */
  readonly asked: string[] = [];
  /** Answers in the place of the service, for the next requests that it says something about. */
  instead: (request: Request) => Response | Promise<Response> | undefined = () => undefined;

  readonly answer = async (request: Request): Promise<Response> => {
    const { pathname, searchParams, search } = new URL(request.url);
    this.asked.push(`${request.method} ${pathname}${search}`);
    const other = await this.instead(request);
    if (other !== undefined) return other;
    if (pathname === "/portal/v1/customers") return Response.json({ customers: this.customers });
    if (request.method === "POST") {
      const id = pathname.slice("/portal/v1/customers/".length, -":accept".length);
      if (!this.customers.some((one) => one.tenant_id === id))
        return problem(404, "supplier_access_not_found");
      this.customers = this.customers.map((one) =>
        one.tenant_id === id ? { ...one, accepted: true } : one,
      );
      return new Response(null, { status: 204 });
    }
    if (pathname.endsWith("/forecasts")) return Response.json({ forecasts: this.forecasts });
    if (pathname.endsWith("/lines")) {
      const after = Number(searchParams.get("cursor") ?? 0);
      const last = after + Number(searchParams.get("limit"));
      const next_cursor = last < this.lines.length ? String(last) : null;
      return Response.json({ items: this.lines.slice(after, last), next_cursor });
    }
    const found = this.forecasts.find((one) => pathname.endsWith(one.id));
    return found === undefined ? problem(404, "supplier_copy_not_found") : Response.json(found);
  };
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
  const provider = fakeProvider("horizon-portal-web");
  provider.organizations = []; // the suppliers' realm has none
  provider.api = service.answer;
  const left: string[] = [];
  const posted: string[] = [];
  const session = portalSession({
    config: () => Promise.resolve({ issuer: ISSUER }),
    open: (url) => left.push(url),
    post: (url) => posted.push(url),
  });
  return { provider, service, session, left, posted };
}

/** Opens the portal at `path`, for a person who has just signed in. */
export async function openPortal(path: string, service = new FakeService()): Promise<Opened> {
  const opened = world(service);
  await opened.session.signIn({ returnTo: path });
  await opened.session.complete(opened.provider.follow(opened.left.pop() ?? ""));
  window.history.replaceState(null, "", path);
  render(<App session={opened.session} />);
  return opened;
}
