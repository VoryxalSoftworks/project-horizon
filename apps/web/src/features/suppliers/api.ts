/** The calls of the suppliers' screens: who the suppliers are, who comes in for them, what they get, and the copies. */
import type { components } from "@horizon/api-client-ts";
import { PAGE } from "@horizon/web-kit/forecast";
import { body, type Page } from "@horizon/web-kit/lib";

import { api } from "../../api/client";

type Schemas = components["schemas"];
export type Supplier = Schemas["SupplierOut"];
export type SupplierNames = Schemas["SupplierIn"];
export type Person = Schemas["SupplierPersonOut"];
export type Invitation = Schemas["SupplierPersonIn"];
export type Share = Schemas["SupplierShareOut"];
export type ShareDetail = Schemas["SupplierShareDetailOut"];
export type ShareTerms = Schemas["SupplierShareIn"];
export type Copy = Schemas["SupplierCopyOut"];
export type CopyLine = Schemas["SupplierCopyLineOut"];
export type Plan = Schemas["PlanVersionOut"];

const MOST = 1000; // that one request of the API reads: twice the suppliers that an organization has in use
const PEOPLE = 50;
const SHARES = 200; // as many as are prepared and sent at once
const COPIES = 50;
const PLANS = 20;

/** For an answer without a body. */
function done(call: Promise<{ error?: unknown; response: Response }>): Promise<true> {
  return body(call.then(({ error, response }) => ({ data: response.ok || undefined, error })));
}

export function listSuppliers(ended: boolean, cursor?: string): Promise<Page<Supplier>> {
  return body(api.GET("/v1/suppliers", { params: { query: { ended, limit: MOST, cursor } } }));
}

export function getSupplier(id: string): Promise<Supplier> {
  return body(api.GET("/v1/suppliers/{supplier_id}", { params: { path: { supplier_id: id } } }));
}

/** Sent again with the same key, it makes one supplier. */
export function createSupplier(names: SupplierNames, key: string): Promise<Supplier> {
  const params = { header: { "Idempotency-Key": key } };
  return body(api.POST("/v1/suppliers", { params, body: names }));
}

export function changeSupplier(id: string, names: SupplierNames): Promise<Supplier> {
  const params = { path: { supplier_id: id } };
  return body(api.PUT("/v1/suppliers/{supplier_id}", { params, body: names }));
}

export function endSupplier(id: string): Promise<true> {
  const params = { path: { supplier_id: id } };
  return done(api.POST("/v1/suppliers/{supplier_id}:end", { params }));
}

/** The newest first, those whose access ended too. */
export function listPeople(supplierId: string, cursor?: string): Promise<Page<Person>> {
  const params = { path: { supplier_id: supplierId }, query: { limit: PEOPLE, cursor } };
  return body(api.GET("/v1/suppliers/{supplier_id}/people", { params }));
}

/** Sent again with the same key, it invites once. */
export function invitePerson(
  supplierId: string,
  invitation: Invitation,
  key: string,
): Promise<unknown> {
  const params = { path: { supplier_id: supplierId }, header: { "Idempotency-Key": key } };
  return body(api.POST("/v1/suppliers/{supplier_id}/people", { params, body: invitation }));
}

/** A year more, from now. */
export function renewPerson(supplierId: string, personId: string): Promise<unknown> {
  const params = { path: { supplier_id: supplierId, person_id: personId } };
  return body(api.POST("/v1/suppliers/{supplier_id}/people/{person_id}:renew", { params }));
}

export function endPerson(supplierId: string, personId: string): Promise<true> {
  const params = { path: { supplier_id: supplierId, person_id: personId } };
  return done(api.POST("/v1/suppliers/{supplier_id}/people/{person_id}:end", { params }));
}

/** What a supplier gets, or what all of them do: the newest first. */
export function listShares(supplierId?: string, cursor?: string): Promise<Page<Share>> {
  const query = { supplier_id: supplierId, limit: SHARES, cursor };
  return body(api.GET("/v1/supplier-shares", { params: { query } }));
}

/** With its items, and the version that a change of it names. */
export async function getShare(id: string): Promise<{ share: ShareDetail; version: string }> {
  const params = { path: { share_id: id } };
  const call = api.GET("/v1/supplier-shares/{share_id}", { params });
  const share = await body(call);
  const { response } = await call;
  return { share, version: response.headers.get("ETag") ?? "" };
}

/** Sent again with the same key, it makes one. */
export function createShare(supplierId: string, terms: ShareTerms, key: string): Promise<Share> {
  const params = { header: { "Idempotency-Key": key } };
  return body(
    api.POST("/v1/supplier-shares", { params, body: { ...terms, supplier_id: supplierId } }),
  );
}

export function changeShare(id: string, version: string, terms: ShareTerms): Promise<Share> {
  const params = { path: { share_id: id }, header: { "If-Match": version } };
  return body(api.PUT("/v1/supplier-shares/{share_id}", { params, body: terms }));
}

export function endShare(id: string): Promise<true> {
  const params = { path: { share_id: id } };
  return done(api.POST("/v1/supplier-shares/{share_id}:end", { params }));
}

/** Asks for a copy of each share: the ids of the copies, in the order of the shares. */
export async function prepareCopies(shareIds: string[], key: string): Promise<string[]> {
  const params = { header: { "Idempotency-Key": key } };
  const { copies } = await body(
    api.POST("/v1/supplier-copies", { params, body: { share_ids: shareIds } }),
  );
  return copies.map(({ id }) => id);
}

export function getCopy(id: string): Promise<Copy> {
  return body(api.GET("/v1/supplier-copies/{copy_id}", { params: { path: { copy_id: id } } }));
}

export function listCopyLines(id: string, cursor?: string): Promise<Page<CopyLine>> {
  const params = { path: { copy_id: id }, query: { limit: PAGE, cursor } };
  return body(api.GET("/v1/supplier-copies/{copy_id}/lines", { params }));
}

/** All of them, or none. */
export function sendCopies(ids: string[]): Promise<unknown> {
  return body(api.POST("/v1/supplier-copies:send", { body: { copy_ids: ids } }));
}

export function withdrawCopy(id: string): Promise<Copy> {
  return body(
    api.POST("/v1/supplier-copies/{copy_id}:withdraw", { params: { path: { copy_id: id } } }),
  );
}

/** The copies of a share that matter now. */
export interface CurrentCopies {
  /** What the supplier reads. */
  open?: Copy;
  /** One asked for since: it is being prepared, waits to be sent, or failed. */
  coming?: Copy;
}

/** Shares in use as they are now, by id. One that is not there has ended. */
export async function currentShares(ids: readonly string[]): Promise<Map<string, Share>> {
  const wanted = new Set(ids);
  const found = new Map<string, Share>();
  let cursor: string | undefined;
  do {
    const page = await listShares(undefined, cursor);
    for (const share of page.items) if (wanted.has(share.id)) found.set(share.id, share);
    cursor = page.next_cursor ?? undefined;
  } while (cursor !== undefined && found.size < wanted.size);
  return found;
}

/** Reads from the newest copy back to the last that was sent, which is seldom beyond the first page. Preparing a copy
 * closes those that wait, so nothing older than the last sent one is open. */
export async function currentCopies(shareId: string): Promise<CurrentCopies> {
  const found: CurrentCopies = {};
  let cursor: string | undefined;
  for (let first = true; first || cursor !== undefined; first = false) {
    const query = { share_id: shareId, limit: COPIES, cursor };
    const page = await body(api.GET("/v1/supplier-copies", { params: { query } }));
    const newest = first ? page.items[0] : undefined;
    if (newest !== undefined && ["preparing", "ready", "failed"].includes(newest.status))
      found.coming = newest;
    found.open = page.items.find(({ status }) => status === "open");
    if (page.items.some(({ sent_at }) => sent_at !== null)) return found;
    cursor = page.next_cursor ?? undefined;
  }
  return found;
}

/** The plan of a scope that the next copy takes: the last one that was published, also once it is frozen. */
export async function lastPublished(scope: string): Promise<Plan | undefined> {
  const read = (status: "published" | "frozen") =>
    body(api.GET("/v1/plan-versions", { params: { query: { scope, status, limit: PLANS } } }));
  const [published, frozen] = await Promise.all([read("published"), read("frozen")]);
  return [...published.items, ...frozen.items].reduce<Plan | undefined>(
    (last, plan) => (last === undefined || publishedAt(plan) > publishedAt(last) ? plan : last),
    undefined,
  );
}

const publishedAt = (plan: Plan) => Date.parse(plan.published_at ?? "") || 0;

/** The scopes that have a published plan, by name. */
export async function publishedScopes(): Promise<string[]> {
  const read = (status: "published" | "frozen") =>
    body(api.GET("/v1/plan-versions", { params: { query: { status, limit: MOST } } }));
  const [published, frozen] = await Promise.all([read("published"), read("frozen")]);
  return [...new Set([...published.items, ...frozen.items].map(({ scope }) => scope))].sort();
}

/** The address of each member, by the id of their account. */
export async function memberAddresses(): Promise<Map<string, string>> {
  const { items } = await body(api.GET("/v1/members", { params: { query: { limit: MOST } } }));
  return new Map(items.flatMap(({ user_id: id, email }) => (email === null ? [] : [[id, email]])));
}
