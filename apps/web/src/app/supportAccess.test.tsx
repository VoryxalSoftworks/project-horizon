/** The support access screen inside the app, against an API that keeps the accesses and moves them on. */
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { Session } from "@horizon/web-kit/session";
import { axeViolations, fakeProvider, focused, type FakeProvider } from "@horizon/web-kit/testing";

import type { SupportAccess } from "../features/admin/support/api";
import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { openApp } from "../test/app";
import { ptBR } from "../test/intl";
import { apiFor, meFixture } from "../test/me";

const PATH = "/admin/support-access";
const REASON = "A previsão de dezembro falhou e vamos ver por quê";
const admin = meFixture({
  roles: ["tenant-admin"],
  permissions: ["data.read", "support_access.manage", "users.manage", "audit.read"],
});
const at = (hours: number) => new Date(Date.now() + hours * 3_600_000).toISOString();

function access(change: Partial<SupportAccess> = {}): SupportAccess {
  return {
    id: "a-1",
    requested_by: "person-of-horizon",
    reason: REASON,
    hours: 2,
    state: "waiting",
    requested_at: at(-1),
    answer_by: at(71),
    answered_at: null,
    answered_by: null,
    ends_at: null,
    ended_at: null,
    ended_by: null,
    reads: 0,
    list_version: null,
    ...change,
  };
}
const OPEN = {
  state: "open",
  answered_at: at(-0.5),
  answered_by: "user-1",
  ends_at: at(1.5),
  reads: 3,
  list_version: 3,
} as const;

let provider: FakeProvider;
let session: Session;
let accesses: SupportAccess[];
let sent: string[];
let bodies: string[];
let instead: ((path: string) => Response | Promise<Response> | undefined) | undefined;

function open(me = admin) {
  provider.api = async (request) => {
    const path = new URL(request.url).pathname.replace("/api/v1", "");
    if (path === "/members")
      return Response.json({
        items: [{ id: "m1", user_id: "user-1", email: "ana@example.test" }],
        next_cursor: null,
      });
    if (!path.startsWith("/support-accesses")) return apiFor(me)(request);
    if (request.method === "GET") return Response.json({ items: accesses, next_cursor: null });
    sent.push(path);
    bodies.push(await request.clone().text());
    const other = instead?.(path);
    if (other !== undefined) return other;
    const step = path.split(":")[1];
    const moved = step === "approve" ? OPEN : { state: "ended" as const, ended_at: at(0) };
    accesses = accesses.map((one) => ({
      ...one,
      ...(step === "decline" ? { state: "declined", answered_at: at(0) } : moved),
      ...(step === "end" ? { ended_by: "tenant" } : {}),
    }));
    return Response.json(accesses[0]);
  };
  return openApp(PATH, session);
}

const button = (name: string) => screen.getByRole("button", { name });
const card = (id: keyof typeof ptBR) => screen.findByRole("region", { name: ptBR[id] });

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  provider = fakeProvider();
  session = new Session();
  accesses = [access()];
  sent = [];
  bodies = [];
  instead = undefined;
});

afterEach(() => {
  session.close();
  localStorage.clear();
});

describe("the support access screen", () => {
  it("shows the reason, the hours and what support sees before the approval", async () => {
    open();
    const request = await card("admin.support.waiting");
    expect(request).toHaveTextContent(REASON);
    expect(request).toHaveTextContent("2 horas a partir da aprovação");
    expect(request).toHaveTextContent("person-of-horizon");
    expect(await axeViolations()).toEqual([]);

    fireEvent.click(button(ptBR["admin.support.approve"]));
    const form = screen.getByRole("form", { name: ptBR["admin.support.confirm"] });
    expect(form).toHaveFocus();
    for (const id of [
      "admin.support.sees.runs",
      "admin.support.sees.loads",
      "admin.support.sees.plans",
      "admin.support.sees.numbers",
      "admin.support.sees.schedules",
      "admin.support.sees.settings",
      "admin.support.sees.connections",
      "admin.support.sees.webhooks",
      "admin.support.not.money",
      "admin.support.names",
      "admin.support.not.change",
      "admin.support.not.download",
      "admin.support.not.people",
      "admin.support.kept",
    ] as const)
      expect(within(form).getByText(ptBR[id])).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
  });

  it("sends nothing before the confirmation", async () => {
    open();
    await card("admin.support.waiting");
    fireEvent.click(button(ptBR["admin.support.approve"]));
    fireEvent.click(button(ptBR["common.close"]));
    await focused(() => button(ptBR["admin.support.approve"]));
    expect(sent).toEqual([]);

    fireEvent.click(button(ptBR["admin.support.approve"]));
    fireEvent.click(button("Aprovar por 2 horas"));
    const opened = await card("admin.support.open");
    expect(sent).toEqual(["/support-accesses/a-1:approve"]);
    expect(screen.getByText(ptBR["admin.support.done.approve"])).toHaveFocus();
    expect(opened).toHaveTextContent("ana@example.test");
    expect(screen.queryByRole("region", { name: ptBR["admin.support.waiting"] })).toBeNull();
  });

  it("declines a request without another question", async () => {
    open();
    await card("admin.support.waiting");
    fireEvent.click(button(ptBR["admin.support.decline"]));
    expect(await screen.findByText(ptBR["admin.support.done.decline"])).toHaveFocus();
    expect(await card("admin.support.past")).toHaveTextContent(
      ptBR["admin.support.state.declined"],
    );
    expect(sent).toEqual(["/support-accesses/a-1:decline"]);
  });

  it("ends an open access at once", async () => {
    accesses = [access(OPEN)];
    open();
    await card("admin.support.open");
    fireEvent.click(button(ptBR["admin.support.end"]));
    expect(await screen.findByText(ptBR["admin.support.done.end"])).toHaveFocus();
    expect(await card("admin.support.past")).toHaveTextContent(
      ptBR["admin.support.endedBy.tenant"],
    );
    expect(sent).toEqual(["/support-accesses/a-1:end"]);
  });

  it("an answer given meanwhile is shown", async () => {
    open();
    await card("admin.support.waiting");
    instead = () => {
      accesses = [access({ ...OPEN, answered_by: "user-2" })]; // another admin was faster
      return Response.json({ code: "support_access_wrong_state" }, { status: 409 });
    };
    fireEvent.click(button(ptBR["admin.support.decline"]));
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["admin.support.error.moved"]);
    expect(await card("admin.support.open")).toHaveTextContent("user-2");
  });

  it("does not claim how a step went when no answer came, and reads the list again", async () => {
    open();
    await card("admin.support.waiting");
    instead = () => {
      accesses = [access(OPEN)];
      return Promise.reject(new TypeError("connection lost"));
    };
    fireEvent.click(button(ptBR["admin.support.approve"]));
    fireEvent.click(button("Aprovar por 2 horas"));
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["admin.support.error.unknown"]);
    expect(await card("admin.support.open")).toBeInTheDocument();
    expect(sent).toHaveLength(1);
  });

  it("lists waiting, open and past accesses", async () => {
    accesses = [
      access({ id: "a-5" }),
      access({ id: "a-4", ...OPEN }),
      access({ ...OPEN, id: "a-3", state: "ended", ended_at: at(-1), ended_by: "time", reads: 1 }),
      access({ id: "a-2", state: "unanswered", ended_at: at(-2) }),
      access({ id: "a-1", state: "withdrawn", ended_at: at(-3) }),
    ];
    const router = open();
    const past = await card("admin.support.past");
    await card("admin.support.waiting");
    await card("admin.support.open");
    expect(within(past).getAllByRole("listitem")).toHaveLength(3);
    for (const id of [
      "admin.support.endedBy.time",
      "admin.support.state.unanswered",
      "admin.support.state.withdrawn",
    ] as const)
      expect(past).toHaveTextContent(ptBR[id]);
    expect(await axeViolations()).toEqual([]);

    fireEvent.click(within(past).getByRole("link", { name: "1 consulta, ver na auditoria" }));
    await waitFor(() => {
      expect(router.state.location.pathname).toBe("/admin/audit");
    });
    expect(router.state.location.search).toEqual({ target: "a-3" });
  });

  it("sends the version of the list it shows", async () => {
    open();
    await card("admin.support.waiting");
    fireEvent.click(button(ptBR["admin.support.approve"]));
    fireEvent.click(button("Aprovar por 2 horas"));
    await card("admin.support.open");
    expect(bodies.map((one) => JSON.parse(one) as unknown)).toEqual([{ list_version: 3 }]);
  });

  it("says what each access covers", async () => {
    accesses = [
      access({ id: "a-3" }),
      access({ id: "a-2", ...OPEN }),
      access({ ...OPEN, id: "a-1", state: "ended", ended_at: at(-1), list_version: 1 }),
    ];
    open();
    const covers = ptBR["admin.support.covers"];
    expect(await card("admin.support.waiting")).not.toHaveTextContent(covers); // nothing is approved yet
    expect(await card("admin.support.open")).toHaveTextContent(ptBR["admin.support.covers.3"]);
    const past = await card("admin.support.past");
    expect(past).toHaveTextContent(ptBR["admin.support.covers.1"]);
    expect(await axeViolations()).toEqual([]);
  });

  it("says when nobody ever asked", async () => {
    accesses = [];
    open();
    expect(await screen.findByText(ptBR["admin.support.none"])).toBeInTheDocument();
  });

  it("is closed to who may not answer", async () => {
    open(meFixture({ permissions: ["data.read", "users.manage", "audit.read"] }));
    expect(
      await screen.findByRole("heading", { name: ptBR["access.denied.title"] }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: ptBR["admin.support.nav"] })).toBeNull();
  });
});
