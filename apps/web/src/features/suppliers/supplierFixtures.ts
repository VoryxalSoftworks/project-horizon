/** Synthetic suppliers, and an API that keeps them as the real one does. Copies are prepared when a test says so. */
import { apiFor, meFixture } from "../../test/me";
import type {
  Copy,
  CopyLine,
  Invitation,
  Person,
  Plan,
  ShareDetail,
  ShareTerms,
  Supplier,
  SupplierNames,
} from "./api";

export const PLANNER = meFixture({
  user_id: "planner",
  permissions: ["data.read", "supplier_shares.manage"],
});
export const ADMIN = meFixture({
  user_id: "admin",
  permissions: ["data.read", "supplier_shares.manage", "suppliers.manage", "users.manage"],
});
export const READER = meFixture({ user_id: "reader" });

const DAY = "2026-12-28T12:00:00Z";
const PERIODS = ["2027-01-04", "2027-01-11"];

export function supplier(change: Partial<Supplier> = {}): Supplier {
  return {
    id: "s1",
    code: "F-10",
    name: "Embalagens Aurora",
    created_at: DAY,
    ended_at: null,
    people: 1,
    shares: 1,
    ...change,
  };
}

export function person(change: Partial<Person> = {}): Person {
  return {
    id: "p1",
    email: "compras@aurora.example",
    state: "active",
    invited_at: DAY,
    accepted_at: DAY,
    ends_at: "2027-12-28T12:00:00Z",
    ended_at: null,
    ...change,
  };
}

export function share(change: Partial<ShareDetail> = {}): ShareDetail {
  return {
    id: "h1",
    supplier_id: "s1",
    name: "Garrafas",
    scope: "default",
    locations: null,
    by_location: false,
    periods: 2,
    revision: 1,
    lines: 2,
    created_at: DAY,
    changed_at: null,
    ended_at: null,
    items: [
      { item_code: "A-1", own_code: "789" },
      { item_code: "A-2", own_code: null },
    ],
    ...change,
  };
}

export function plan(change: Partial<Plan> = {}): Plan {
  return {
    id: "v1",
    scope: "default",
    version: 1,
    name: "Janeiro",
    run_id: "r1",
    based_on: null,
    hierarchies: {},
    demand_types: null,
    status: "published",
    created_at: DAY,
    created_by: "planner",
    submitted_at: DAY,
    submitted_by: "planner",
    published_at: DAY,
    published_by: "planner",
    freezes_at: null,
    superseded_at: null,
    frozen_at: null,
    frozen_by: null,
    ...change,
  };
}

export function copy(change: Partial<Copy> = {}): Copy {
  return {
    id: "c1",
    share_id: "h1",
    supplier_id: "s1",
    share_revision: 1,
    name: "Garrafas",
    by_location: false,
    plan_version_id: "v1",
    plan_published_at: DAY,
    status: "ready",
    error_code: null,
    periods: PERIODS,
    until: "2027-01-18",
    lines: 2,
    missing: [],
    missing_locations: [],
    requested_by: "planner",
    requested_at: DAY,
    sent_by: null,
    sent_at: null,
    closed_at: null,
    lines_deleted_at: null,
    openings: 0,
    first_opened_at: null,
    ...change,
  };
}

export const OPEN: Partial<Copy> = { status: "open", sent_by: "planner", sent_at: DAY };

const NOT_PREPARED: Partial<Copy> = {
  status: "preparing",
  ...{ periods: null, until: null, lines: null, missing: null, missing_locations: null },
};

export function lineOf(item: string, place: number): CopyLine {
  return {
    place,
    item_code: item,
    own_code: item === "A-1" ? "789" : null,
    description: null,
    unit: "UN",
    location_code: null,
    location_name: null,
    quantities: [120, 80],
  };
}

export const refusal = (code: string, status = 409) => Response.json({ code }, { status });

interface Sent {
  method: string;
  path: string;
  body: unknown;
  key: string | null;
  version: string | null;
}

const list = (items: unknown[]) => Response.json({ items, next_cursor: null });
const empty = () => new Response(null, { status: 204 });

export class FakeSuppliers {
  suppliers: Supplier[] = [supplier()];
  people: Person[] = [person()];
  shares: ShareDetail[] = [share()];
  copies: Copy[] = [];
  plans: Plan[] = [plan()];
  members = [{ user_id: "planner", email: "planejamento@acme.example" }];
  /** Every request but the reads, in order. */
  sent: Sent[] = [];
  /** The paths that were read. */
  asked: string[] = [];
  /** Answers the next write instead of the API; or `lost`, which does what was asked and loses the answer; or `down`,
   * after which no copy can be read either. */
  next?: Response | "lost" | "down";
  /** Whether the copies cannot be read. */
  isDown = false;
  /** Whether a copy is prepared at once. */
  quick = true;

  /** The worker prepares what waits. */
  prepare(change: Partial<Copy> = {}) {
    this.copies = this.copies.map((one) =>
      one.status === "preparing"
        ? {
            ...copy(),
            id: one.id,
            share_id: one.share_id,
            supplier_id: one.supplier_id,
            ...this.named(one),
            ...change,
          }
        : one,
    );
  }

  answer(me = PLANNER) {
    return async (request: Request): Promise<Response> => {
      const { pathname, searchParams } = new URL(request.url);
      const path = pathname.replace("/api/v1", "");
      if (request.method === "GET") {
        this.asked.push(path);
        if (this.isDown && path.startsWith("/supplier-copies"))
          throw new TypeError("no connection");
        return this.read(path, searchParams) ?? apiFor(me)(request);
      }
      const text = await request.clone().text();
      const sent = {
        method: request.method,
        path,
        body: text === "" ? undefined : (JSON.parse(text) as unknown),
        key: request.headers.get("Idempotency-Key"),
        version: request.headers.get("If-Match"),
      };
      this.sent.push(sent);
      const { next } = this;
      this.next = undefined;
      if (next instanceof Response) return next;
      const made = this.write(sent, me.user_id);
      this.isDown = next === "down";
      if (next !== undefined) throw new TypeError("the answer was lost");
      return made;
    };
  }

  private named({ share_id: id }: Copy): Partial<Copy> {
    const of = this.shares.find((one) => one.id === id);
    return of === undefined ? {} : { name: of.name, share_revision: of.revision };
  }

  private read(path: string, query: URLSearchParams): Response | undefined {
    const [, kind, id, part] = path.split("/");
    const one = (rows: { id: string }[], code: string, headers?: HeadersInit) => {
      const found = rows.find((row) => row.id === id);
      return found === undefined ? refusal(code, 404) : Response.json(found, { headers });
    };
    if (kind === "suppliers") {
      if (id === undefined)
        return list(
          this.suppliers.filter(
            (row) => (row.ended_at !== null) === (query.get("ended") === "true"),
          ),
        );
      return part === "people" ? list(this.people) : one(this.suppliers, "supplier_not_found");
    }
    if (kind === "supplier-shares") {
      if (id !== undefined) {
        const revision = this.shares.find((row) => row.id === id)?.revision ?? 0;
        return one(this.shares, "supplier_share_not_found", { ETag: `"${String(revision)}"` });
      }
      const of = query.get("supplier_id");
      return list(
        this.shares.filter(
          (row) => row.ended_at === null && (of === null || row.supplier_id === of),
        ),
      );
    }
    if (kind === "supplier-copies") {
      if (id === undefined)
        return list(this.copies.filter((row) => row.share_id === query.get("share_id")));
      if (part !== "lines") return one(this.copies, "supplier_copy_not_found");
      const items = this.shares.find(
        (row) => row.id === this.copies.find((found) => found.id === id)?.share_id,
      )?.items;
      return list((items ?? []).map(({ item_code: code }, place) => lineOf(code, place)));
    }
    if (kind === "plan-versions")
      return list(
        this.plans.filter(
          (row) =>
            row.status === query.get("status") &&
            (query.get("scope") === null || row.scope === query.get("scope")),
        ),
      );
    if (kind === "members") return list(this.members);
    return undefined;
  }

  private write({ method, path, body }: Sent, by: string): Response {
    const [target = "", action] = path.split(":");
    const [, kind, id, , personId] = target.split("/");
    if (kind === "suppliers") {
      if (personId !== undefined) {
        const change: Partial<Person> =
          action === "end"
            ? { state: "ended", ended_at: DAY }
            : { ends_at: "2028-01-01T12:00:00Z" };
        this.people = this.people.map((row) => (row.id === personId ? { ...row, ...change } : row));
        return action === "end" ? empty() : Response.json(this.people[0]);
      }
      if (target.endsWith("/people")) {
        const { email } = body as Invitation;
        const made = person({ id: `p${String(this.people.length + 1)}`, email, state: "inviting" });
        this.people = [made, ...this.people];
        return Response.json(made, { status: 202 });
      }
      if (action === "end") {
        this.suppliers = this.suppliers.map((row) =>
          row.id === id ? { ...row, ended_at: DAY } : row,
        );
        return empty();
      }
      const names = body as SupplierNames;
      if (method === "PUT") {
        this.suppliers = this.suppliers.map((row) => (row.id === id ? { ...row, ...names } : row));
        return Response.json(this.suppliers[0]);
      }
      const made = supplier({ id: `s${String(this.suppliers.length + 1)}`, ...names, shares: 0 });
      this.suppliers = [...this.suppliers, made];
      return Response.json(made, { status: 201 });
    }
    if (kind === "supplier-shares") {
      if (action === "end") {
        this.shares = this.shares.map((row) => (row.id === id ? { ...row, ended_at: DAY } : row));
        return empty();
      }
      const terms = body as ShareTerms & { supplier_id: string };
      const lines = terms.items.length * (terms.by_location ? (terms.locations?.length ?? 1) : 1);
      const change = { ...terms, lines } as Partial<ShareDetail>;
      if (method === "PUT") {
        this.shares = this.shares.map((row) =>
          row.id === id ? { ...row, ...change, revision: row.revision + 1 } : row,
        );
        return Response.json(this.shares[0]);
      }
      const made = share({ id: `h${String(this.shares.length + 1)}`, ...change });
      this.shares = [...this.shares, made];
      return Response.json(made, { status: 201 });
    }
    if (action === undefined) {
      const made = (body as { share_ids: string[] }).share_ids.map((shareId, at) => {
        const of = this.shares.find((row) => row.id === shareId) ?? share();
        return copy({
          ...NOT_PREPARED,
          id: `c${String(this.copies.length + at + 1)}`,
          share_id: shareId,
          supplier_id: of.supplier_id,
          name: of.name,
          share_revision: of.revision,
        });
      });
      this.copies = [...made, ...this.copies];
      if (this.quick) this.prepare({ plan_version_id: this.plans.at(-1)?.id });
      return Response.json({ copies: made }, { status: 202 });
    }
    const ids = id === undefined ? (body as { copy_ids: string[] }).copy_ids : [id];
    const wanted = action === "send" ? "ready" : "open";
    if (!ids.every((one) => this.copies.find((row) => row.id === one)?.status === wanted))
      return refusal("supplier_copy_wrong_state");
    this.copies = this.copies.map((row) => {
      if (!ids.includes(row.id)) return row;
      return action === "send"
        ? { ...row, status: "open", sent_by: by, sent_at: DAY }
        : { ...row, status: "withdrawn", closed_at: DAY };
    });
    return Response.json({ copies: [] });
  }
}
