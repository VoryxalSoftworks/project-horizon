/** Accepting an invitation from the home page, where its mail leads: a user who is signed in and has no role. */
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { Session } from "../auth/session";
import { LOOKS_MS } from "../features/admin/Invitation";
import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { openApp } from "../test/app";
import { axeViolations } from "../test/axe";
import { ptBR } from "../test/intl";
import { apiFor, meFixture } from "../test/me";
import { fakeProvider, type FakeProvider } from "../test/provider";

const ACCEPT = "/api/v1/invitations:accept";
const accepted = {
  id: "c1",
  member_id: "m1",
  kind: "accept",
  status: "running",
  error_code: null,
};

let provider: FakeProvider;
let session: Session;
let admitted: boolean;
let answer: () => Response;

const asked = (path: string) =>
  provider.apiRequests.filter((request) => new URL(request.url).pathname === path).length;

function open() {
  provider.api = (request) =>
    new URL(request.url).pathname === ACCEPT
      ? answer()
      : apiFor(admitted ? meFixture() : meFixture({ roles: [], permissions: [] }))(request);
  openApp("/", session);
}

const accept = async () => {
  fireEvent.click(await screen.findByRole("button", { name: ptBR["admin.invitation.accept"] }));
};
const wait = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  provider = fakeProvider();
  session = new Session();
  admitted = false;
  answer = () => Response.json(accepted, { status: 202 });
});

afterEach(() => {
  vi.useRealTimers();
  session.close();
  localStorage.clear();
});

describe("an invited person", () => {
  it("accepts and gets in, without signing in again", async () => {
    open();
    expect(
      await screen.findByText("Se você recebeu um convite de Acme Foods, aceite-o aqui."),
    ).toBeInTheDocument();
    expect(asked(ACCEPT)).toBe(0); // never on its own: it is recorded as what they did
    expect(await axeViolations()).toEqual([]);
    await accept();
    await wait(1000);
    expect(screen.getByText(ptBR["admin.invitation.working"])).toBeInTheDocument();
    admitted = true;
    await wait(2000);

    const joined = await screen.findByText(ptBR["admin.invitation.joined"]);
    await waitFor(() => {
      expect(joined).toHaveFocus();
    });
    expect(screen.getByRole("link", { name: ptBR["data.nav"] })).toBeInTheDocument();
    expect(screen.queryByText(ptBR["home.noRole"])).not.toBeInTheDocument();
    expect(asked(ACCEPT)).toBe(1);
    const looks = asked("/api/v1/me");
    await wait(60_000);
    expect(asked("/api/v1/me")).toBe(looks); // it stops looking
  });

  it("is told when there is no invitation to accept", async () => {
    answer = () => Response.json({ code: "invitation_not_found" }, { status: 404 });
    open();
    await accept();
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["admin.invitation.none"]);
  });

  it("gets in when the invitation was accepted before", async () => {
    answer = () => {
      admitted = true;
      return Response.json({ code: "invitation_not_found" }, { status: 404 });
    };
    open();
    await accept();
    expect(await screen.findByText(ptBR["admin.invitation.joined"])).toBeInTheDocument();
  });

  it("is not told that there is no invitation when that could not be checked", async () => {
    answer = () => {
      provider.api = () => Promise.reject(new TypeError("offline"));
      return Response.json({ code: "invitation_not_found" }, { status: 404 });
    };
    open();
    await accept();
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["admin.error.unreachable"]);
  });

  it("can try again after a slow change or a failure", async () => {
    open();
    await accept();
    fireEvent.click(screen.getByRole("button", { name: ptBR["admin.invitation.accept"] })); // while it works
    await wait(LOOKS_MS.reduce((sum, one) => sum + one, 1000));
    expect(await screen.findByText(ptBR["admin.invitation.slow"])).toBeInTheDocument();
    expect(asked(ACCEPT)).toBe(1);

    answer = () => Response.json({ code: "workflows_unavailable" }, { status: 503 });
    await accept();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["admin.error.workflows_unavailable"],
    );
    expect(asked(ACCEPT)).toBe(2);
  });
});
