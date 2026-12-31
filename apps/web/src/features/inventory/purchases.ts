/** Purchase suggestions, the decisions on them and their releases: what the screens show, and the calls behind them. */
import type { components, paths } from "@horizon/api-client-ts";

import { api } from "../../api/client";
import { ApiError, body, type Page } from "../../lib/apiError";
import type { Export, ExportFormat } from "../../lib/exports";
import { codeIn } from "./view";

type Schemas = components["schemas"];
export type Suggestion = Schemas["RecommendationOut"];
export type Reason = Schemas["RejectionReason"];
export type Calculation = Schemas["CalculationOut"];
export type Release = Schemas["ReleaseOut"];
export type ReleaseMade = Schemas["ReleaseMade"];

/** The most that one request decides on, or releases by name. */
export const MOST = 500;
const PAGE = 100;
const CALCULATIONS = 20; // the last ones: the newest, and the one that the proposals are of
const LONGEST_CODE = 64; // as the API takes it

/** The lists of the screen. What was released is on a screen of its own, and an expired one is not worth a list. */
export const LISTS = ["proposed", "accepted", "rejected"] as const;
export type Listed = (typeof LISTS)[number];

export interface PurchaseView {
  /** Proposals without it. */
  state?: Listed;
  item?: string;
  location?: string;
}

/** What the address says, without what the API would refuse. */
export function purchaseViewOf(search: Record<string, unknown>): PurchaseView {
  const state = LISTS.find((one) => one === search.state);
  const view: PurchaseView = {
    state: state === "proposed" ? undefined : state,
    item: codeIn(search.item, LONGEST_CODE),
    location: codeIn(search.location, LONGEST_CODE),
  };
  return Object.fromEntries(Object.entries(view).filter(([, value]) => value !== undefined));
}

/** The most urgent first, as the API orders them. */
export function listSuggestions(
  { state = "proposed", item, location }: PurchaseView,
  cursor?: string,
): Promise<Page<Suggestion>> {
  const query = { state, item_code: item, location_code: location, limit: PAGE, cursor };
  return body(api.GET("/v1/recommendations", { params: { query } }));
}

/** What the proposals come from. */
export interface Calculations {
  newest?: Calculation;
  /** The newest that completed: the proposals are its own. */
  completed?: Calculation;
}

export async function readCalculations(): Promise<Calculations> {
  const { items } = await body(
    api.GET("/v1/replenishment-calculations", { params: { query: { limit: CALCULATIONS } } }),
  );
  return { newest: items[0], completed: items.find(({ status }) => status === "completed") };
}

/** Whether a calculation starts by itself after a publication and after newer stock balances. */
export async function readAutomatic(): Promise<boolean> {
  return (await body(api.GET("/v1/inventory/replenishment-settings"))).automatic;
}

export async function saveAutomatic(automatic: boolean): Promise<boolean> {
  const call = api.PUT("/v1/inventory/replenishment-settings", { body: { automatic } });
  return (await body(call)).automatic;
}

/** A decision on several suggestions at once. */
export type Decision = { kind: "accept" } | { kind: "reject"; reason: Reason } | { kind: "reopen" };

/** Each with the revision that is on screen: the API changes all of them or, when one is not as it was, none. */
const seen = (chosen: readonly Suggestion[]) =>
  chosen.map(({ id, revision }) => ({ id, revision }));

export async function decide(
  decision: Decision,
  chosen: readonly Suggestion[],
): Promise<Suggestion[]> {
  const recommendations = seen(chosen);
  const call = () => {
    switch (decision.kind) {
      case "accept":
        return api.POST("/v1/recommendations:accept", { body: { recommendations } });
      case "reject":
        return api.POST("/v1/recommendations:reject", {
          body: { recommendations, reason: decision.reason },
        });
      case "reopen":
        return api.POST("/v1/recommendations:reopen", { body: { recommendations } });
    }
  };
  return (await body<Schemas["DecisionOut"]>(call())).recommendations;
}

export function changeQuantity(
  { id, revision }: Suggestion,
  quantity: number,
): Promise<Suggestion> {
  return body(
    api.PUT("/v1/recommendations/{recommendation_id}/quantity", {
      params: { path: { recommendation_id: id } },
      body: { revision, quantity },
    }),
  );
}

/** What the API answers when a suggestion is not as it was on screen. */
type Refusal =
  paths["/v1/recommendations:accept"]["post"]["responses"][409]["content"]["application/problem+json"];

/** Of a decision that was refused: the suggestions that are not as they were on screen, as they are now. */
export function changedIn(error: ApiError): Suggestion[] {
  return (error.problem as Refusal | undefined)?.recommendations ?? [];
}

const LOST = new Set(["unreachable", "unexpected", "internal_error"]);

/** Whether a request that failed with `code` may have been carried out all the same. */
export const maybeMade = (code: string): boolean => LOST.has(code);

/** Whether a suggestion is as a decision of this person leaves it. Taking back names nobody, so there it counts only
 * for one that was sent before and whose answer was lost. */
export function isDecided(
  now: Suggestion,
  decision: Decision,
  userId: string,
  sentBefore: boolean,
): boolean {
  switch (decision.kind) {
    case "accept":
      return now.state === "accepted" && now.decided_by === userId;
    case "reject":
      return (
        now.state === "rejected" && now.decided_by === userId && now.reason === decision.reason
      );
    case "reopen":
      return sentBefore && (now.state === "proposed" || now.state === "expired");
  }
}

/** For good: the chosen ones, or all that are accepted. Sent again with the same key, it makes one release: `replayed`
 * says that an earlier request made it, and then what it says is as it was at that time. */
export async function makeRelease(
  chosen: readonly Suggestion[] | undefined,
  key: string,
): Promise<{ release: ReleaseMade; replayed: boolean }> {
  let replayed = false;
  const call = async () => {
    const answer = await api.POST("/v1/purchase-releases", {
      params: { header: { "Idempotency-Key": key } },
      body: chosen === undefined ? {} : { recommendations: seen(chosen) },
    });
    replayed = answer.response.headers.has("Idempotent-Replayed");
    return answer;
  };
  return { release: await body(call()), replayed };
}

export function listReleases(cursor?: string): Promise<Page<Release>> {
  return body(api.GET("/v1/purchase-releases", { params: { query: { limit: PAGE, cursor } } }));
}

export function requestReleaseExport(releaseId: string, format: ExportFormat): Promise<Export> {
  return body(
    api.POST("/v1/purchase-releases/{release_id}/exports", {
      params: { path: { release_id: releaseId } },
      body: { format },
    }),
  );
}
