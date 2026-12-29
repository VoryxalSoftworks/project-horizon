/** The API keys screen inside the app, against an API that keeps the keys it is asked for. */
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Session } from "@horizon/web-kit/session";
import { axeViolations, fakeProvider, type FakeProvider } from "@horizon/web-kit/testing";

import type { ApiKey } from "../features/admin/apiKeys";
import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { openApp } from "../test/app";
import { ptBR } from "../test/intl";
import { apiFor, meFixture } from "../test/me";

const PATH = "/admin/api-keys";
const SECRET = "hzk_synthetic-text-of-a-key";
const admin = meFixture({
  roles: ["tenant-admin"],
  permissions: ["data.read", "data.ingest", "api_keys.manage", "users.manage"],
});
const day = 86_400_000;
/** The new key's card, once its effects ran: they take the focus and listen to the page, and can run after the key is
 * there to be found. */
const shown = () =>
  waitFor(() => {
    expect(screen.getByRole("region", { name: ptBR["admin.apiKeys.made"] })).toHaveFocus();
  });
const at = (days: number) => new Date(Date.now() + days * day).toISOString();

function apiKey(change: Partial<ApiKey>): ApiKey {
  return {
    id: "k-erp",
    name: "ERP",
    permissions: ["data.ingest"],
    created_by: "user-1",
    created_at: at(-1),
    expires_at: at(300),
    revoked_at: null,
    ...change,
  };
}

let provider: FakeProvider;
let session: Session;
let keys: ApiKey[];
let sent: { method: string; path: string; body: unknown }[];
let asked: string[];
let held: Promise<void> | undefined; // what the answer to a change waits for
let refusal: { code: string; status: number } | "lost" | undefined;

function open(me = admin) {
  provider.api = async (request) => {
    const { pathname, searchParams } = new URL(request.url);
    const path = pathname.replace("/api/v1", "");
    if (request.method === "GET") {
      asked.push(path);
      if (path === "/members")
        return Response.json({
          items: [{ id: "m1", user_id: "user-1", email: "ana@example.test" }],
          next_cursor: null,
        });
      if (path !== "/api-keys") return apiFor(me)(request);
      const from = Number(searchParams.get("cursor") ?? 0);
      const to = from + Number(searchParams.get("limit"));
      return Response.json({
        items: keys.slice(from, to),
        next_cursor: to < keys.length ? String(to) : null,
      });
    }
    const text = await request.clone().text();
    const body = text === "" ? undefined : (JSON.parse(text) as Partial<ApiKey>);
    sent.push({ method: request.method, path, body });
    await held;
    if (refusal !== undefined && refusal !== "lost")
      return Response.json({ code: refusal.code }, { status: refusal.status });
    if (request.method === "DELETE") {
      keys = keys.map((one) =>
        path === `/api-keys/${one.id}` ? { ...one, revoked_at: at(0) } : one,
      );
      return new Response(null, { status: 204 });
    }
    const made = apiKey({ id: "k-new", name: body?.name, permissions: body?.permissions });
    keys = [made, ...keys];
    if (refusal === "lost") throw new TypeError("connection lost");
    return Response.json({ ...made, key: SECRET }, { status: 201 });
  };
  return openApp(PATH, session);
}

const click = (name: string) => {
  fireEvent.click(screen.getByRole("button", { name }));
};
const rowOf = async (name: string) =>
  (await screen.findByRole("rowheader", { name })).closest("tr") as HTMLTableRowElement;
const revokeOf = (name: string) => `${ptBR["admin.apiKeys.revoke"]}: ${name}`;

/** Fills in the form and sends it. */
async function make(name = " BI ") {
  await rowOf("ERP");
  click(ptBR["admin.apiKeys.new"]);
  fireEvent.change(screen.getByLabelText(ptBR["admin.apiKeys.name"]), { target: { value: name } });
  fireEvent.click(screen.getByRole("checkbox", { name: ptBR["admin.permission.data.read"] }));
  click(ptBR["admin.apiKeys.make"]);
}

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  provider = fakeProvider();
  session = new Session();
  keys = [apiKey({})];
  sent = [];
  asked = [];
  refusal = undefined;
  held = undefined;
});

afterEach(() => {
  vi.restoreAllMocks();
  Reflect.deleteProperty(navigator, "clipboard");
  session.close();
  localStorage.clear();
});

describe("the API keys screen", () => {
  it("lists the keys with maker, permissions, expiry and state, and revokes only working ones", async () => {
    keys = [
      apiKey({ permissions: ["data.ingest", "data.read"], expires_at: "2099-12-31T12:00:00Z" }),
      apiKey({ id: "2", name: "BI", created_by: "user-gone", expires_at: at(-1) }),
      apiKey({ id: "3", name: "Old", revoked_at: at(-2), expires_at: at(-1) }),
      apiKey({ id: "4", name: "Directory", permissions: ["scim.provision"] }),
    ];
    open();
    const working = await rowOf("ERP");
    expect(screen.getByRole("link", { name: ptBR["admin.apiKeys.nav"] })).toBeInTheDocument();
    await waitFor(() => {
      expect(working).toHaveTextContent("ana@example.test");
    });
    expect(working).toHaveTextContent("Enviar dados e Ler dados e previsões");
    expect(working).toHaveTextContent("31/12/2099");
    expect(working).toHaveTextContent(ptBR["admin.apiKeys.state.active"]);
    expect(within(working).getByRole("button")).toHaveAccessibleName(revokeOf("ERP"));
    const expired = await rowOf("BI");
    expect(expired).toHaveTextContent("user-gone");
    expect(expired).toHaveTextContent(ptBR["admin.apiKeys.state.expired"]);
    expect(within(expired).queryByRole("button")).not.toBeInTheDocument();
    const revoked = await rowOf("Old");
    expect(revoked).toHaveTextContent(ptBR["admin.apiKeys.state.revoked"]);
    expect(within(revoked).queryByRole("button")).not.toBeInTheDocument();
    expect(await rowOf("Directory")).toHaveTextContent(ptBR["admin.permission.scim.provision"]);
    expect(await axeViolations()).toEqual([]);
  });

  it("is closed to who may not manage keys", async () => {
    open(meFixture({ permissions: ["data.read", "users.manage"] }));
    expect(
      await screen.findByRole("heading", { name: ptBR["access.denied.title"] }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: ptBR["admin.apiKeys.nav"] })).not.toBeInTheDocument();
    expect(asked).not.toContain("/api-keys");
  });

  it("shows makers by id to who may not read the members, and says when there is no key", async () => {
    const me = meFixture({ permissions: ["api_keys.manage"] });
    const router = open(me);
    expect(await rowOf("ERP")).toHaveTextContent("user-1");
    expect(asked).not.toContain("/members");
    keys = [];
    await router.navigate({ to: "/" });
    await router.navigate({ to: PATH });
    expect(await screen.findByText(ptBR["admin.apiKeys.none"])).toBeInTheDocument();
  });

  it("loads the next page of keys", async () => {
    keys = Array.from({ length: 51 }, (_, index) =>
      apiKey({ id: String(index), name: `key ${String(index)}` }),
    );
    open();
    await rowOf("key 49");
    expect(screen.queryByRole("rowheader", { name: "key 50" })).not.toBeInTheDocument();
    click(ptBR["common.more"]);
    expect(await rowOf("key 50")).toBeInTheDocument();
  });

  it("asks for a name, a permission the maker holds and a number of days", async () => {
    open();
    await rowOf("ERP");
    click(ptBR["admin.apiKeys.new"]);
    expect(
      screen.queryByRole("checkbox", { name: ptBR["admin.permission.forecast_runs.start"] }),
    ).not.toBeInTheDocument(); // not held
    const days = screen.getByLabelText(ptBR["admin.apiKeys.days"]);
    expect(days).toHaveValue(365);
    fireEvent.change(days, { target: { value: "366" } });
    click(ptBR["admin.apiKeys.make"]);
    expect(screen.getByLabelText(ptBR["admin.apiKeys.name"])).toBeInvalid();
    expect(days).toBeInvalid();
    expect(screen.getByRole("alert")).toHaveTextContent(ptBR["admin.apiKeys.noPermission"]);
    expect(sent).toEqual([]);
    expect(await axeViolations()).toEqual([]);
  });

  it("shows a new key once, with a warning, and copies it", async () => {
    const writeText = vi.fn(() => Promise.resolve());
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    open();
    await make();
    expect(await screen.findByText(SECRET)).toBeInTheDocument();
    await shown();
    expect(document.activeElement).toHaveAccessibleDescription(ptBR["admin.apiKeys.once"]);
    expect(screen.getByText(ptBR["admin.apiKeys.once"])).toBeInTheDocument();
    expect(await rowOf("BI")).toBeInTheDocument(); // the list was read again
    expect(sent).toEqual([
      {
        method: "POST",
        path: "/api-keys",
        body: { name: "BI", permissions: ["data.read"], expires_in_days: 365 },
      },
    ]);
    expect(await axeViolations()).toEqual([]);
    click(ptBR["admin.apiKeys.copy"]);
    expect(await screen.findByText(ptBR["admin.apiKeys.copied"])).toBeInTheDocument();
    expect(writeText).toHaveBeenCalledExactlyOnceWith(SECRET);
    writeText.mockRejectedValueOnce(new Error("refused"));
    click(ptBR["admin.apiKeys.copy"]);
    expect(await screen.findByText(ptBR["admin.apiKeys.notCopied"])).toBeInTheDocument();
    expect(screen.getByRole("button", { name: ptBR["admin.apiKeys.new"] })).toBeDisabled();
    click(ptBR["admin.apiKeys.kept"]);
    expect(screen.queryByText(SECRET)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: ptBR["admin.apiKeys.new"] })).toHaveFocus();
  });

  it("keeps the key nowhere", async () => {
    const said = (["log", "info", "warn", "error", "debug"] as const).map((level) =>
      vi.spyOn(console, level),
    );
    const router = open();
    await make();
    await screen.findByText(SECRET);
    const kept = () =>
      JSON.stringify([
        Object.entries(localStorage),
        Object.entries(sessionStorage),
        document.cookie,
        window.location.href,
        window.history.state,
        router.history.location,
        said.map(({ mock }) =>
          mock.calls.map((call) =>
            call.map((one: unknown) => (one instanceof Error ? String(one) : one)),
          ),
        ),
      ]);
    expect(kept()).not.toContain(SECRET);
    for (const field of document.querySelectorAll("input"))
      expect(field.value).not.toContain(SECRET);
    await router.navigate({ to: "/" });
    await router.navigate({ to: PATH });
    await rowOf("BI");
    expect(document.documentElement.outerHTML).not.toContain(SECRET);
    expect(kept()).not.toContain(SECRET);
  });

  it("forgets the key when the browser puts the page away", async () => {
    open();
    await make();
    await shown();
    fireEvent(window, new Event("pagehide"));
    expect(screen.queryByText(SECRET)).not.toBeInTheDocument();
  });

  it.each(["lost", { code: "internal_error", status: 500 }] as const)(
    "says that a key may have been made, and sends once, when the answer is %j",
    async (answer) => {
      refusal = answer;
      open();
      await make();
      expect(await screen.findByText(ptBR["admin.apiKeys.mayBeMade"])).toBeInTheDocument();
      if (answer === "lost") expect(await rowOf("BI")).toBeInTheDocument();
      await waitFor(() => {
        expect(asked.filter((path) => path === "/api-keys")).toHaveLength(2); // read again
      });
      expect(sent).toHaveLength(1);
    },
  );

  it.each(["make", "revoke"] as const)(
    "lets nothing else be asked while it waits to %s a key",
    async (change) => {
      let answer: () => void = () => undefined;
      held = new Promise((resolve) => {
        answer = resolve;
      });
      keys = [apiKey({}), apiKey({ id: "k-2", name: "Other" })];
      open();
      if (change === "make") await make();
      else {
        await rowOf("ERP");
        click(revokeOf("ERP"));
        click(ptBR["admin.apiKeys.revoke"]);
      }
      click(ptBR[change === "make" ? "admin.apiKeys.make" : "admin.apiKeys.revoke"]); // again
      await waitFor(() => {
        expect(sent).toHaveLength(1);
      });
      for (const name of [ptBR["admin.apiKeys.new"], revokeOf("Other"), ptBR["common.close"]])
        expect(screen.getByRole("button", { name })).toBeDisabled();
      answer();
      await screen.findByText(change === "make" ? SECRET : /^ERP foi revogada/);
      expect(screen.getByRole("button", { name: revokeOf("Other") })).toBeEnabled();
      expect(sent).toHaveLength(1);
    },
  );

  it.each([
    ["api_key_limit_reached", 409, "admin.apiKeys.limit"],
    ["invalid_api_key", 422, "admin.apiKeys.refused"],
  ] as const)("keeps the form open when the API answers %s", async (code, status, message) => {
    refusal = { code, status };
    open();
    await make();
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR[message]);
    expect(screen.getByLabelText(ptBR["admin.apiKeys.name"])).toHaveValue(" BI ");
  });

  it("revokes only after a confirmation that says the key stops within 30 seconds", async () => {
    open();
    await rowOf("ERP");
    click(revokeOf("ERP"));
    expect(screen.getByRole("form", { name: revokeOf("ERP") })).toHaveFocus();
    expect(screen.getByText(/^Revogar ERP\? .* em até 30 segundos/)).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
    click(ptBR["common.close"]);
    expect(screen.getByRole("button", { name: revokeOf("ERP") })).toHaveFocus();
    expect(sent).toEqual([]);
    click(revokeOf("ERP"));
    click(ptBR["admin.apiKeys.revoke"]);
    const done = await screen.findByText(/^ERP foi revogada\. .* 30 segundos/);
    await waitFor(() => {
      expect(done).toHaveFocus();
    });
    expect(sent).toEqual([{ method: "DELETE", path: "/api-keys/k-erp", body: undefined }]);
    await waitFor(async () => {
      expect(await rowOf("ERP")).toHaveTextContent(ptBR["admin.apiKeys.state.revoked"]);
    });
  });

  it("keeps the confirmation open when the key is not found", async () => {
    refusal = { code: "api_key_not_found", status: 404 };
    open();
    await rowOf("ERP");
    click(revokeOf("ERP"));
    click(ptBR["admin.apiKeys.revoke"]);
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["admin.apiKeys.notFound"]);
  });
});
