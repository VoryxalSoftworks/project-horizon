/** The audit log screen inside the app. */
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { Session } from "../auth/session";
import type { AuditEvent } from "../features/admin/audit";
import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { openApp } from "../test/app";
import { axeViolations } from "../test/axe";
import { ptBR } from "../test/intl";
import { apiFor, meFixture } from "../test/me";
import { fakeProvider, type FakeProvider } from "../test/provider";

const PATH = "/admin/audit";
const admin = meFixture({
  roles: ["tenant-admin"],
  permissions: ["data.read", "users.manage", "audit.read"],
});
const bia = {
  id: "m-bia",
  user_id: "user-2",
  email: "bia@example.test",
  roles: ["viewer"],
  state: "active",
  expires_at: null,
};

function event(change: Partial<AuditEvent>): AuditEvent {
  return {
    id: "e1",
    occurred_at: "2026-12-24T15:00:00Z",
    actor_type: "user",
    actor_id: "user-2",
    action: "upload.requested",
    target_type: "upload",
    target_id: "u-1",
    details: {},
    request_id: "r-1",
    trace_id: null,
    ip: "203.0.113.7",
    user_agent: "Browser/1.0",
    address_cleared: false,
    ...change,
  };
}

let provider: FakeProvider;
let session: Session;
let asked: URLSearchParams[];
let answer: (query: URLSearchParams) => Response;

const page = (items: AuditEvent[], next_cursor: string | null = null) =>
  Response.json({ items, next_cursor });

function open(path = PATH, me = admin) {
  provider.api = (request) => {
    const { pathname, searchParams } = new URL(request.url);
    if (pathname === "/api/v1/members") return Response.json({ items: [bia], next_cursor: null });
    if (pathname !== "/api/v1/audit-events") return apiFor(me)(request);
    asked.push(searchParams);
    return answer(searchParams);
  };
  return openApp(path, session);
}

const rowWith = async (text: string) =>
  (await screen.findByRole("cell", { name: text })).closest("tr") as HTMLTableRowElement;
const set = (id: "from" | "to" | "action" | "actor" | "target", value: string) => {
  fireEvent.change(screen.getByLabelText(ptBR[`admin.audit.${id}`]), { target: { value } });
};
const click = (name: string) => {
  fireEvent.click(screen.getByRole("button", { name }));
};

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  provider = fakeProvider();
  session = new Session();
  asked = [];
  answer = () => page([event({})]);
});

afterEach(() => {
  session.close();
  localStorage.clear();
});

describe("the audit log screen", () => {
  it("says who did what on what, in words, and by id for who is no longer a member", async () => {
    answer = () =>
      page([
        event({ action: "member.roles_changed", target_id: "user-2" }),
        event({ id: "e2", actor_id: "user-gone", action: "invitation.requested" }),
        event({ id: "e3", actor_type: "system", actor_id: "wf-9", action: "batch.failed" }),
        event({ id: "e4", action: "thing.invented" }),
        event({ id: "e5", actor_type: "platform_admin", action: "subscription.changed" }),
      ]);
    open();
    const first = await rowWith(ptBR["admin.action.member.roles_changed"]);
    await waitFor(() => {
      expect(within(first).getAllByText("bia@example.test")).toHaveLength(2); // who, and on whom
    });
    expect(await rowWith(ptBR["admin.action.invitation.requested"])).toHaveTextContent("user-gone");
    expect(await rowWith(ptBR["admin.action.batch.failed"])).toHaveTextContent(
      ptBR["admin.actor.system"],
    );
    expect(await rowWith(ptBR["admin.action.subscription.changed"])).toHaveTextContent(
      ptBR["admin.actor.platform_admin"],
    );
    expect(await rowWith("thing.invented")).toBeInTheDocument(); // one this version does not know
    expect(await axeViolations()).toEqual([]);
  });

  it("is closed to who may not read it", async () => {
    open(PATH, meFixture());
    expect(
      await screen.findByRole("heading", { name: ptBR["access.denied.title"] }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: ptBR["admin.audit.nav"] })).not.toBeInTheDocument();
    expect(asked).toEqual([]);
  });

  it("filters by day, action, person and what was changed, and keeps the filters in the address", async () => {
    const router = open();
    await screen.findByRole("option", { name: "bia@example.test" });
    set("from", "2026-12-01");
    set("to", "2026-12-24");
    set("action", "upload.requested");
    set("actor", "user-2");
    set("target", " u-1 ");
    expect(asked).toHaveLength(1); // nothing is asked while the filters are being chosen
    click(ptBR["admin.audit.apply"]);
    await waitFor(() => {
      expect(asked).toHaveLength(2);
    });

    expect(Object.fromEntries(asked[1] ?? [])).toEqual({
      limit: "50",
      from: new Date(2026, 11, 1).toISOString(),
      to: new Date(2026, 11, 25).toISOString(),
      action: "upload.requested",
      actor_id: "user-2",
      target_id: "u-1",
    });
    expect(router.state.location.search).toEqual({
      from: "2026-12-01",
      to: "2026-12-24",
      action: "upload.requested",
      actor: "user-2",
      target: "u-1",
    });
    click(ptBR["admin.audit.clear"]);
    await waitFor(() => {
      expect(router.state.location.search).toEqual({});
    });
    expect(screen.getByLabelText(ptBR["admin.audit.from"])).toHaveValue("");
  });

  it("opens with the filters of the address, also of a person who left and an action it does not know", async () => {
    answer = () => page([]);
    open(`${PATH}?actor=user-gone&action=thing.invented&from=never`);
    expect(await screen.findByText(ptBR["admin.audit.none"])).toBeInTheDocument();
    expect(Object.fromEntries(asked[0] ?? [])).toEqual({
      limit: "50",
      action: "thing.invented",
      actor_id: "user-gone",
    });
    expect(screen.getByLabelText(ptBR["admin.audit.actor"])).toHaveValue("user-gone");
    expect(screen.getByLabelText(ptBR["admin.audit.action"])).toHaveValue("thing.invented");
  });

  it("leaves out of an address what is no filter, and still filters from there", async () => {
    open(`${PATH}?action=Drop%20table&target=true&actor=%7B%22a%22%3A1%7D&other=1`);
    await rowWith(ptBR["admin.action.upload.requested"]);
    expect(Object.fromEntries(asked[0] ?? [])).toEqual({ limit: "50" });
    set("target", "u-1");
    click(ptBR["admin.audit.apply"]);
    await waitFor(() => {
      expect(asked.at(-1)?.get("target_id")).toBe("u-1");
    });
    await waitFor(() => {
      expect(screen.getByRole("heading", { name: ptBR["admin.audit.results"] })).toHaveFocus();
    });
  });

  it("words a refusal as one of the filters", async () => {
    answer = () => Response.json({ code: "validation_failed" }, { status: 422 });
    open();
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["admin.audit.refused"]);
  });

  it("leads from a member's event to what was asked and to what was done, which hold other ids", async () => {
    answer = () => page([event({ action: "member.roles_requested", target_id: "m-bia" })]);
    open();
    await screen.findByRole("option", { name: "bia@example.test" });
    const row = await rowWith(ptBR["admin.action.member.roles_requested"]);
    fireEvent.click(within(row).getByRole("button", { name: /^Ver: Membro/ }));
    const targetIn = (name: string) =>
      new URL(screen.getByRole<HTMLAnchorElement>("link", { name }).href).searchParams.get(
        "target",
      );
    expect(targetIn(ptBR["admin.audit.asked"])).toBe("m-bia");
    expect(targetIn(ptBR["admin.audit.made"])).toBe("user-2");
  });

  it("opens an event, and leads to everything about the same item", async () => {
    answer = () => page([event({ details: { size: 10, file_format: "csv", note: null } })]);
    open();
    const row = await rowWith(ptBR["admin.action.upload.requested"]);
    const show = within(row).getByRole("button");
    expect(show).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(show);
    expect(show).toHaveAttribute("aria-expanded", "true");
    for (const text of ["upload.requested", "203.0.113.7", "Browser/1.0", "r-1", "csv", "10", "–"])
      expect(screen.getByText(text)).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);

    fireEvent.click(screen.getByRole("link", { name: ptBR["admin.audit.sameTarget"] }));
    await waitFor(() => {
      expect(asked.at(-1)?.get("target_id")).toBe("u-1");
    });
    expect(screen.getByLabelText(ptBR["admin.audit.target"])).toHaveValue("u-1");
  });

  it("says that an address was removed, and not that there never was one", async () => {
    const without = { ip: null, user_agent: null };
    answer = () =>
      page([
        event({ ...without, address_cleared: true }),
        event({ ...without, id: "e2", action: "mapping.saved" }),
      ]);
    open();
    fireEvent.click(within(await rowWith(ptBR["admin.action.mapping.saved"])).getByRole("button"));
    expect(screen.queryByText(ptBR["admin.audit.cleared"])).not.toBeInTheDocument();
    fireEvent.click(
      within(await rowWith(ptBR["admin.action.upload.requested"])).getByRole("button"),
    );
    expect(screen.getAllByText(ptBR["admin.audit.cleared"])).toHaveLength(2);
  });

  it("reads a page at a time, and again after a failure", async () => {
    answer = () => Response.json({ code: "rate_limited" }, { status: 429 });
    open();
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["admin.error.rate_limited"]);
    answer = (query) =>
      query.has("cursor")
        ? page([event({ id: "e2", action: "mapping.saved" })])
        : page([event({})], "next");
    click(ptBR["common.retry"]);
    await rowWith(ptBR["admin.action.upload.requested"]);
    click(ptBR["common.more"]);
    expect(await rowWith(ptBR["admin.action.mapping.saved"])).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: ptBR["admin.action.upload.requested"] })).toBeVisible();
  });
});
