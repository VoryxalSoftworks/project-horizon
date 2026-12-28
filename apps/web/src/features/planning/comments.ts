/** The comments on a plan (05-planning-engine §5.7): the calls behind the panel and the marks of the grid. */
import type { components } from "@horizon/api-client-ts";
import { body, type Page } from "@horizon/web-kit/lib";

import { api } from "../../api/client";
import { pageOf } from "./api";
import type { Cell } from "./edits";
import type { Path, View } from "./view";

export type Comment = components["schemas"]["CommentOut"];
export type Person = components["schemas"]["PersonOut"];
export type GridComments = components["schemas"]["GridCommentsOut"];

/** What a comment is on: cells, or an event of the log of edits. */
export type On = { cell: Cell } | { adjustment_id: string };

/** The comments on something, without their replies, the newest first. */
export function listComments(planId: string, on: On, cursor?: string): Promise<Page<Comment>> {
  return body(
    api.POST("/v1/plan-versions/{plan_version_id}/comments:query", {
      params: { path: { plan_version_id: planId } },
      body: { ...on, limit: 50, cursor },
    }),
  );
}

/** The replies to a comment, the oldest first. */
export function listReplies(planId: string, id: string, cursor?: string): Promise<Page<Comment>> {
  return body(
    api.GET("/v1/plan-versions/{plan_version_id}/comments/{comment_id}/replies", {
      params: { path: { plan_version_id: planId, comment_id: id }, query: { limit: 50, cursor } },
    }),
  );
}

export function readComment(planId: string, id: string): Promise<Comment> {
  return body(
    api.GET("/v1/plan-versions/{plan_version_id}/comments/{comment_id}", {
      params: { path: { plan_version_id: planId, comment_id: id } },
    }),
  );
}

/** The comment, and the one that it replies to, which says what both are on. */
export async function readThread(planId: string, id: string): Promise<Comment> {
  const found = await readComment(planId, id);
  return found.reply_to === null ? found : readComment(planId, found.reply_to);
}

/** Its id. Sent again with the same key and the same words, it is one comment. */
export async function writeComment(
  planId: string,
  on: On | { reply_to: string },
  words: { text: string; mentions: string[] },
  key: string,
): Promise<string> {
  const { id } = await body(
    api.POST("/v1/plan-versions/{plan_version_id}/comments", {
      params: { path: { plan_version_id: planId }, header: { "Idempotency-Key": key } },
      body: { ...words, ...on },
    }),
  );
  return id;
}

/** Its text and its mentions are gone for good. */
export async function deleteComment(planId: string, id: string): Promise<void> {
  const call = api.DELETE("/v1/plan-versions/{plan_version_id}/comments/{comment_id}", {
    params: { path: { plan_version_id: planId, comment_id: id } },
  });
  await body(call.then(({ error, response }) => ({ data: response.ok || undefined, error })));
}

/** Whom a comment may mention, by the start of their address; with `mayApprove`, who may own a demand review. */
export async function findPeople(
  planId: string,
  start: string,
  mayApprove = false,
): Promise<Person[]> {
  const { items } = await body(
    api.GET("/v1/plan-versions/{plan_version_id}/people", {
      params: {
        path: { plan_version_id: planId },
        query: { q: start, ...(mayApprove && { may_approve: true }) },
      },
    }),
  );
  return items;
}

/** How many comments are on the cells of some rows inside `path`. */
export function countComments(
  planId: string,
  view: View,
  path: Path,
  codes: (string | null)[],
): Promise<GridComments> {
  const { rows, parents, filters, bucket, first, last, demand_type } = pageOf(view, path);
  return body(
    api.POST("/v1/plan-versions/{plan_version_id}/grid:comments", {
      params: { path: { plan_version_id: planId } },
      body: { rows, parents, filters, bucket, first, last, demand_type, codes },
    }),
  );
}

/** What the comment itself is on; undefined for a reply. */
export function onOf(comment: Comment): On | undefined {
  if (comment.adjustment_id !== null) return { adjustment_id: comment.adjustment_id };
  if (comment.cell === null) return undefined;
  const { scope, first, last, demand_type: demand } = comment.cell;
  return { cell: { scope, first, last, demand_type: demand ?? undefined } };
}
