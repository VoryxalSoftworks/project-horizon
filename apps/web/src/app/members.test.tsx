/** The members screen inside the app, against an API that makes each change on the second read of its outcome. */
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { Session } from "../auth/session";
import type { Member, MemberChange } from "../features/admin/api";
import { READ_MS, READS } from "../features/admin/outcome";
import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { openApp } from "../test/app";
import { axeViolations } from "../test/axe";
import { ptBR } from "../test/intl";
import { apiFor, meFixture } from "../test/me";
import { fakeProvider, type FakeProvider } from "../test/provider";

const PATH = "/admin/members";
const admin = meFixture({ roles: ["tenant-admin"], permissions: ["data.read", "users.manage"] });

function member(change: Partial<Member>): Member {
  return {
    id: "m-bia",
    user_id: "user-2",
    email: "bia@example.test",
    roles: ["viewer"],
    state: "active",
    expires_at: null,
    through_provider: false,
    roles_from_provider: false,
    ...change,
  };
}
const own = member({ id: "m-ana", user_id: "user-1", email: "ana@example.test" });
const day = 86_400_000;

let provider: FakeProvider;
let session: Session;
let members: Member[];
let version: string;
let ended: Partial<MemberChange>;
let refusal: { code: string; status: number } | undefined;
let sent: { method: string; path: string; headers: Headers; body: unknown }[];
let reads: number;
let limits: number[];
let held: Promise<void> | undefined; // what the answer to a change waits for

function open(me = admin) {
  provider.api = async (request) => {
    const { pathname } = new URL(request.url);
    const path = pathname.replace("/api/v1", "");
    if (path === "/members") {
      const { searchParams } = new URL(request.url);
      const from = Number(searchParams.get("cursor") ?? 0);
      const to = from + Number(searchParams.get("limit"));
      limits.push(to - from);
      return Response.json({
        items: members.slice(from, to),
        next_cursor: to < members.length ? String(to) : null,
      });
    }
    if (request.method === "GET" && path.startsWith("/members/"))
      return Response.json(
        members.find(({ id }) => path === `/members/${id}`),
        { headers: { ETag: version } },
      );
    const change = { id: "c1", member_id: "m-bia", kind: "roles", error_code: null };
    if (path === "/member-changes/c1") {
      reads += 1;
      return Response.json({ ...change, status: "running", ...(reads > 1 ? ended : {}) });
    }
    if (request.method === "GET") return apiFor(me)(request);
    const text = await request.clone().text();
    sent.push({
      method: request.method,
      path,
      headers: request.headers,
      body: text === "" ? undefined : (JSON.parse(text) as unknown),
    });
    await held;
    if (refusal !== undefined)
      return Response.json({ code: refusal.code }, { status: refusal.status });
    return Response.json({ ...change, status: "running" }, { status: 202 });
  };
  return openApp(PATH, session);
}

const wait = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
const click = (name: string) => {
  fireEvent.click(screen.getByRole("button", { name }));
};
const rowOf = async (name: string) =>
  (await screen.findByRole("rowheader", { name: new RegExp(name) })).closest(
    "tr",
  ) as HTMLTableRowElement;
const role = (name: "viewer" | "approver" | "tenant-admin") =>
  screen.getByRole("checkbox", { name: ptBR[`admin.role.${name}`] });
const on = (action: string) => `${action}: bia@example.test`;

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  provider = fakeProvider();
  session = new Session();
  members = [own, member({})];
  version = '"v1"';
  ended = { status: "done" };
  refusal = undefined;
  sent = [];
  reads = 0;
  limits = [];
  held = undefined;
});

afterEach(() => {
  vi.useRealTimers();
  session.close();
  localStorage.clear();
});

describe("the members screen", () => {
  it("shows who is a member, who was invited, and offers nothing on oneself", async () => {
    const soon = new Date(Date.now() + day).toISOString();
    members = [
      own,
      member({ roles: ["demand-planner", "approver"] }),
      member({ id: "3", email: "caio@example.test", state: "invited", expires_at: soon }),
      member({
        id: "4",
        email: "davi@example.test",
        state: "invited",
        expires_at: new Date(Date.now() - day).toISOString(),
      }),
      member({ id: "5", user_id: "user-5", email: null, state: "disabled" }),
    ];
    open();
    const mine = await rowOf("ana@");
    expect(mine).toHaveTextContent(ptBR["admin.members.you"]);
    expect(within(mine).queryByRole("button")).not.toBeInTheDocument();
    expect(await rowOf("bia@")).toHaveTextContent("Planejador de demanda e Aprovador");
    expect(await rowOf("caio@")).toHaveTextContent("Pode ser aceito até");
    expect(await rowOf("davi@")).toHaveTextContent(ptBR["admin.state.expired"]);
    expect(await rowOf("user-5")).toHaveTextContent(ptBR["admin.state.disabled"]);
    expect(await axeViolations()).toEqual([]);
  });

  it("says who came through the provider, and that its groups decide their roles", async () => {
    members = [
      own,
      member({ through_provider: true, roles_from_provider: true }),
      member({
        id: "m-caio",
        user_id: "user-3",
        email: "caio@example.test",
        through_provider: true,
      }),
    ];
    open();
    const [through, decided] = [
      ptBR["admin.members.throughProvider"],
      ptBR["admin.members.rolesFromProvider"],
    ];
    const bia = within(await rowOf("bia@example.test"));
    expect(bia.getByText(through)).toBeInTheDocument();
    expect(bia.getByText(decided)).toBeInTheDocument();
    expect(
      bia.queryByRole("button", { name: on(ptBR["admin.members.changeRoles"]) }),
    ).not.toBeInTheDocument();
    const caio = within(await rowOf("caio@example.test")); // no pairs: administrators give the roles
    expect(caio.getByText(through)).toBeInTheDocument();
    expect(caio.queryByText(decided)).not.toBeInTheDocument();
    expect(
      caio.getByRole("button", { name: new RegExp(ptBR["admin.members.changeRoles"]) }),
    ).toBeInTheDocument();
    expect(within(await rowOf("ana@example.test")).queryByText(through)).not.toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
  });

  it("is closed to who may not manage users", async () => {
    open(meFixture());
    expect(
      await screen.findByRole("heading", { name: ptBR["access.denied.title"] }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: ptBR["admin.nav"] })).not.toBeInTheDocument();
  });

  it("invites by e-mail with roles, once, and shows how it ended", async () => {
    open();
    await rowOf("bia@");
    click(ptBR["admin.members.invite"]);
    click(ptBR["admin.members.send"]);
    expect(screen.getByLabelText(ptBR["admin.members.email"])).toBeInvalid();
    expect(screen.getByRole("alert")).toHaveTextContent(ptBR["admin.members.noRole"]);
    expect(sent).toEqual([]);

    fireEvent.change(screen.getByLabelText(ptBR["admin.members.email"]), {
      target: { value: " Caio@example.test " },
    });
    fireEvent.click(role("approver"));
    fireEvent.click(role("viewer"));
    fireEvent.change(screen.getByLabelText(ptBR["admin.members.mailLocale"]), {
      target: { value: "en" },
    });
    expect(await axeViolations()).toEqual([]);
    click(ptBR["admin.members.send"]);
    click(ptBR["admin.members.send"]); // a second click while it is sent
    expect(await screen.findByText(ptBR["admin.change.working"])).toBeInTheDocument();
    expect(screen.queryByLabelText(ptBR["admin.members.email"])).not.toBeInTheDocument();
    members = [...members, member({ id: "3", email: "caio@example.test", state: "invited" })];
    await wait(READ_MS * 2 + 50);

    expect(
      await screen.findByText(/^Convite enviado para Caio@example.test\./),
    ).toBeInTheDocument();
    expect(await rowOf("caio@")).toBeInTheDocument(); // the list was read again
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({
      method: "POST",
      path: "/invitations",
      body: { email: "Caio@example.test", roles: ["approver", "viewer"], locale: "en" },
    });
    expect(sent[0]?.headers.get("Idempotency-Key")).toMatch(/^[0-9a-f-]{36}$/);
  });

  it("keeps the form and its key when the answer is lost, and takes another for another invitation", async () => {
    members = [
      own,
      member({ state: "invited", expires_at: new Date(Date.now() - day).toISOString() }),
    ];
    refusal = { code: "workflows_unavailable", status: 503 };
    open();
    await rowOf("bia@");
    click(on(ptBR["admin.members.inviteAgain"]));
    expect(screen.getByLabelText(ptBR["admin.members.email"])).toHaveValue("bia@example.test");
    expect(role("viewer")).toBeChecked();
    click(ptBR["admin.members.send"]);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["admin.error.workflows_unavailable"],
    );
    click(ptBR["admin.members.send"]);
    await waitFor(() => {
      expect(sent).toHaveLength(2);
    });
    await screen.findByRole("alert");
    fireEvent.click(role("approver"));
    click(ptBR["admin.members.send"]);
    await waitFor(() => {
      expect(sent).toHaveLength(3);
    });
    const [first, second, third] = sent.map(({ headers }) => headers.get("Idempotency-Key"));
    expect(second).toBe(first);
    expect(third).not.toBe(first);
  });

  it.each(["change_not_made", "last_tenant_admin", "change_lost"] as const)(
    "says in words that a change ended with %s",
    async (code) => {
      ended = { status: "failed", error_code: code };
      open();
      await rowOf("bia@");
      click(on(ptBR["admin.members.remove"]));
      click(ptBR["admin.members.remove"]);
      await screen.findByText(ptBR["admin.change.working"]);
      await wait(READ_MS * 2 + 50);
      expect(await screen.findByRole("alert")).toHaveTextContent(ptBR[`admin.error.${code}`]);
    },
  );

  it("changes roles from the version it read, and asks again when someone else was first", async () => {
    open();
    await rowOf("bia@");
    click(on(ptBR["admin.members.changeRoles"]));
    expect(await screen.findByRole("checkbox", { name: ptBR["admin.role.viewer"] })).toBeChecked();
    expect(await axeViolations()).toEqual([]);
    fireEvent.click(role("viewer"));
    click(ptBR["admin.members.saveRoles"]);
    expect(screen.getByRole("alert")).toHaveTextContent(ptBR["admin.members.noRole"]);
    expect(sent).toEqual([]);

    await wait(0); // the refused submit ends
    fireEvent.click(role("tenant-admin"));
    refusal = { code: "precondition_failed", status: 412 };
    members = [own, member({ roles: ["approver"] })];
    version = '"v2"';
    click(ptBR["admin.members.saveRoles"]);
    expect(await screen.findByText(ptBR["admin.error.member_changed"])).toBeInTheDocument();
    await waitFor(() => {
      expect(role("approver")).toBeChecked(); // as they are now
    });
    expect(role("tenant-admin")).not.toBeChecked();

    refusal = undefined;
    fireEvent.click(role("viewer"));
    click(ptBR["admin.members.saveRoles"]);
    await screen.findByText(ptBR["admin.change.working"]);
    expect(sent.map(({ headers, body }) => [headers.get("If-Match"), body])).toEqual([
      ['"v1"', { roles: ["tenant-admin"] }],
      ['"v2"', { roles: ["approver", "viewer"] }],
    ]);
  });

  it("removes only after a confirmation, and one change at a time", async () => {
    open();
    await rowOf("bia@");
    click(on(ptBR["admin.members.remove"]));
    expect(screen.getByText(/^Remover bia@example.test\?/)).toBeInTheDocument();
    expect(screen.getByRole("form", { name: on(ptBR["admin.members.remove"]) })).toHaveFocus();
    click(ptBR["common.close"]);
    expect(screen.getByRole("button", { name: on(ptBR["admin.members.remove"]) })).toHaveFocus();
    expect(sent).toEqual([]);
    click(on(ptBR["admin.members.remove"]));
    click(ptBR["admin.members.remove"]);
    const working = await screen.findByText(ptBR["admin.change.working"]);
    await waitFor(() => {
      expect(working.parentElement).toHaveFocus();
    });
    expect(screen.getByRole("button", { name: ptBR["admin.members.invite"] })).toBeDisabled();
    expect(sent).toMatchObject([{ method: "DELETE", path: "/members/m-bia" }]);
  });

  it("asks again before it removes someone who accepted since the list was read", async () => {
    const invited = member({
      state: "invited",
      expires_at: new Date(Date.now() + day).toISOString(),
    });
    members = [own, invited];
    open();
    await rowOf("bia@");
    click(on(ptBR["admin.members.cancelInvitation"]));
    members = [own, member({})]; // accepted meanwhile
    click(ptBR["admin.members.cancelInvitation"]);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["admin.error.member_state_changed"],
    );
    expect(screen.getByText(/^Remover bia@example.test\?/)).toBeInTheDocument();
    expect(sent).toEqual([]);
    click(ptBR["admin.members.remove"]);
    await screen.findByText(ptBR["admin.change.working"]);
    expect(sent).toMatchObject([{ method: "DELETE" }]);
  });

  it("lets nothing else be asked while a request is on its way", async () => {
    let answer: () => void = () => undefined;
    held = new Promise((resolve) => {
      answer = resolve;
    });
    refusal = { code: "own_membership", status: 409 };
    open();
    await rowOf("bia@");
    click(on(ptBR["admin.members.remove"]));
    click(ptBR["admin.members.remove"]);
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    for (const name of [
      ptBR["common.close"],
      ptBR["admin.members.invite"],
      on(ptBR["admin.members.changeRoles"]),
    ])
      expect(screen.getByRole("button", { name })).toBeDisabled();
    answer();
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["admin.error.own_membership"]);
    expect(screen.getByRole("button", { name: ptBR["common.close"] })).toBeEnabled();
  });

  it("reads the list again as far as it was shown, and keeps it on screen meanwhile", async () => {
    members = [
      own,
      ...Array.from({ length: 119 }, (_, index) =>
        member({ id: `m${String(index)}`, email: `p${String(index)}@example.test` }),
      ),
    ];
    open();
    await rowOf("p0@");
    click(ptBR["common.more"]);
    await rowOf("p90@");
    click(`${ptBR["admin.members.remove"]}: p90@example.test`);
    click(ptBR["admin.members.remove"]);
    await screen.findByText(ptBR["admin.change.working"]);
    members = members.filter(({ id }) => id !== "m90");
    await wait(READ_MS * 2 + 50);
    await screen.findByText(ptBR["admin.change.done"]);
    await waitFor(() => {
      expect(screen.queryByRole("rowheader", { name: /p90@/ })).not.toBeInTheDocument();
    });
    expect(screen.getByRole("rowheader", { name: /p95@/ })).toBeInTheDocument();
    expect(limits).toEqual([50, 50, 100]);
  });

  it("keeps the confirmation open when the API refuses it", async () => {
    refusal = { code: "own_membership", status: 409 };
    open();
    await rowOf("bia@");
    click(on(ptBR["admin.members.remove"]));
    click(ptBR["admin.members.remove"]);
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["admin.error.own_membership"]);
    expect(reads).toBe(0);
  });

  it("stops waiting for a change that does not end, and when the page is left", async () => {
    ended = {};
    open();
    await rowOf("bia@");
    click(on(ptBR["admin.members.remove"]));
    click(ptBR["admin.members.remove"]);
    await screen.findByText(ptBR["admin.change.working"]);
    await wait(READ_MS * (READS + 1));
    expect(await screen.findByText(ptBR["admin.change.slow"])).toBeInTheDocument();
    expect(reads).toBe(READS);

    await rowOf("bia@");
    click(on(ptBR["admin.members.remove"]));
    click(ptBR["admin.members.remove"]);
    await screen.findByText(ptBR["admin.change.working"]);
    cleanup();
    const before = reads;
    await wait(READ_MS * 5);
    expect(reads).toBe(before);
  });
});
