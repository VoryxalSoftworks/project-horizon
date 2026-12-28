/** The calls of the members screen and of an invitee. Each returns the body or throws an `ApiError`. */
import type { components } from "@horizon/api-client-ts";
import { body, type Page } from "@horizon/web-kit/lib";

import { api } from "../../api/client";

export type Member = components["schemas"]["MemberOut"];
export type MemberChange = components["schemas"]["MemberChangeOut"];
export type Invitation = components["schemas"]["InvitationIn"];
export type Role = Invitation["roles"][number];
export type MailLocale = NonNullable<Invitation["locale"]>;

export function listMembers(limit: number, cursor?: string): Promise<Page<Member>> {
  return body(api.GET("/v1/members", { params: { query: { limit, cursor } } }));
}

/** A member and its version, which a change of the roles names. */
export async function getMember(memberId: string): Promise<{ member: Member; version: string }> {
  const call = api.GET("/v1/members/{member_id}", { params: { path: { member_id: memberId } } });
  const member = await body(call);
  const { response } = await call;
  return { member, version: response.headers.get("ETag") ?? "" };
}

/** Sent again with the same key, it invites once. */
export function invite(invitation: Invitation, key: string): Promise<MemberChange> {
  return body(
    api.POST("/v1/invitations", {
      params: { header: { "Idempotency-Key": key } },
      body: invitation,
    }),
  );
}

export function changeRoles(
  memberId: string,
  version: string,
  roles: Role[],
): Promise<MemberChange> {
  return body(
    api.PUT("/v1/members/{member_id}/roles", {
      params: { path: { member_id: memberId }, header: { "If-Match": version } },
      body: { roles },
    }),
  );
}

export function removeMember(memberId: string): Promise<MemberChange> {
  return body(api.DELETE("/v1/members/{member_id}", { params: { path: { member_id: memberId } } }));
}

export function getChange(changeId: string): Promise<MemberChange> {
  return body(
    api.GET("/v1/member-changes/{change_id}", { params: { path: { change_id: changeId } } }),
  );
}

/** Accepts the caller's own invitation to the organization they are signed in to. Safe to repeat. */
export function acceptInvitation(): Promise<MemberChange> {
  return body(api.POST("/v1/invitations:accept"));
}
