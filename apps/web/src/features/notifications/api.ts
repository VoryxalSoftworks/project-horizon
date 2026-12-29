/** The calls for the signed-in user's own notifications. Each returns the body or throws an `ApiError`. */
import type { components } from "@horizon/api-client-ts";
import { ApiError, body, type Page } from "@horizon/web-kit/lib";

import { api } from "../../api/client";

export type Notification = components["schemas"]["NotificationOut"];
export type Preference = components["schemas"]["Preference"];

export function listNotifications(cursor?: string): Promise<Page<Notification>> {
  return body(api.GET("/v1/notifications", { params: { query: { limit: 50, cursor } } }));
}

export async function countUnread(): Promise<number> {
  return (await body(api.GET("/v1/notifications/unread-count"))).unread;
}

export async function markRead(id: string): Promise<void> {
  const params = { path: { notification_id: id } };
  const { response } = await api.POST("/v1/notifications/{notification_id}:read", { params });
  if (!response.ok) throw new ApiError("unexpected");
}

export async function readPreferences(): Promise<Preference[]> {
  return (await body(api.GET("/v1/me/notification-preferences"))).preferences;
}

export async function savePreferences(preferences: Preference[]): Promise<void> {
  await body(api.PUT("/v1/me/notification-preferences", { body: { preferences } }));
}
