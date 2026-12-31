/** The directory's card of the company sign-in screen, inside the app, against an API that keeps the keys. */
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Session } from "@horizon/web-kit/session";
import { axeViolations, fakeProvider, type FakeProvider } from "@horizon/web-kit/testing";

import {
  afterRevoking,
  type PersonWithAccess,
  type ProvisioningKey,
} from "../features/admin/sso/provisioning";
import { catalogues, LOCALE_STORAGE_KEY, LOCALES } from "../i18n/locales";
import { openApp } from "../test/app";
import { ptBR } from "../test/intl";
import { apiFor, meFixture } from "../test/me";

const PATH = "/admin/sso";
const SECRET = "hzk_synthetic-text-of-a-key";
const admin = meFixture({
  roles: ["tenant-admin"],
  permissions: ["data.read", "sso.manage", "api_keys.manage", "users.manage"],
});
const DAY = 86_400_000;
const at = (days: number) => new Date(Date.now() + days * DAY).toISOString();

function key(change: Partial<ProvisioningKey> = {}): ProvisioningKey {
  return {
    id: "k-old",
    name: "Entra",
    created_by: "user-1",
    created_at: at(-300),
    expires_at: at(200),
    ends_soon: false,
    revoked_at: null,
    last_used_at: at(-0.01),
    ...change,
  };
}

function person(change: Partial<PersonWithAccess> = {}): PersonWithAccess {
  return {
    id: "p1",
    email: "ana@example.test",
    name: "Ana Souza",
    deleted: false,
    asked_at: at(-1),
    reason: "last_tenant_admin",
    ...change,
  };
}

let provider: FakeProvider;
let session: Session;
let keys: ProvisioningKey[];
let ended: ProvisioningKey | null;
let kept: PersonWithAccess[];
let domainState: string;
let keysRefused: boolean;
let refusal: "lost" | { code: string; status: number } | undefined;
let sent: { method: string; path: string; body: unknown }[];
let asked: string[];

const PAGE = 2; // people the API gives at a time here

async function change(request: Request, path: string): Promise<Response> {
  const text = await request.clone().text();
  const body = text === "" ? undefined : (JSON.parse(text) as { name: string });
  sent.push({ method: request.method, path, body });
  if (refusal !== undefined && refusal !== "lost")
    return Response.json({ code: refusal.code }, { status: refusal.status });
  if (request.method === "DELETE") {
    const gone = keys.find(({ id }) => path === `/api-keys/${id}`);
    keys = keys.filter((one) => one !== gone);
    if (gone !== undefined) ended = { ...gone, revoked_at: at(0) };
    return new Response(null, { status: 204 });
  }
  const made = key({ id: "k-new", name: body?.name, last_used_at: null, expires_at: at(365) });
  keys = [made, ...keys];
  if (refusal === "lost") throw new TypeError("connection lost");
  return Response.json({ ...made, key: SECRET }, { status: 201 });
}

function open(me = admin) {
  provider.api = (request) => {
    const { pathname, searchParams } = new URL(request.url);
    const path = pathname.replace("/api/v1", "");
    if (request.method !== "GET") return change(request, path);
    asked.push(path);
    if (path === "/sso")
      return Response.json({
        sign_in_path: "/sso/acme",
        redirect_uri: null,
        entity_id: null,
        domains: [
          {
            id: "d1",
            name: "acme.com",
            state: domainState,
            error_code: null,
            record_name: "_horizon-verification.acme.com",
            record_value: "horizon-verification=0123",
            proven_at: null,
          },
        ],
        connection: null,
      });
    if (path === "/provisioning/keys")
      return keysRefused
        ? Response.json({ code: "outside_data_scope" }, { status: 403 })
        : Response.json({
            keys,
            last_ended: keys.length === 0 ? ended : null,
            last_called_at: keys.find((one) => one.last_used_at !== null)?.last_used_at ?? null,
          });
    if (path === "/provisioning/people")
      return Response.json({
        provisioned: 1234,
        active: 1230,
        inactive: 4,
        with_access: kept.length,
      });
    if (path === "/provisioning/people/with-access") {
      const from = Number(searchParams.get("cursor") ?? 0);
      return Response.json({
        items: kept.slice(from, from + PAGE),
        next_cursor: from + PAGE < kept.length ? String(from + PAGE) : null,
      });
    }
    return apiFor(me)(request);
  };
  return openApp(PATH, session);
}

const button = (name: string) => screen.getByRole("button", { name });
const click = (name: string) => {
  fireEvent.click(button(name));
};
const card = async () =>
  within(await screen.findByRole("region", { name: ptBR["admin.directory.title"] }));
const revokeOf = (name: string) => `${ptBR["admin.apiKeys.revoke"]}: ${name}`;
/** The start of a message, up to its first value. */
const start = (message: string) => new RegExp(`^${(message.split("{")[0] ?? "").trim()}`);

/** Opens the form of a new key and sends it. */
async function make(opener: string = ptBR["admin.directory.make"]) {
  fireEvent.click(await screen.findByRole("button", { name: opener }));
  click(ptBR["admin.apiKeys.make"]);
}

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  provider = fakeProvider();
  session = new Session();
  keys = [key()];
  ended = null;
  kept = [];
  domainState = "proven";
  keysRefused = false;
  refusal = undefined;
  sent = [];
  asked = [];
});

afterEach(() => {
  vi.restoreAllMocks();
  Reflect.deleteProperty(navigator, "clipboard");
  session.close();
  localStorage.clear();
});

describe("the directory's card", () => {
  it("shows the address to set at the provider, and copies it", async () => {
    const writeText = vi.fn(() => Promise.resolve());
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    open();
    const address = `${window.location.origin}/api/v1/scim/v2`;
    expect((await card()).getByText(address)).toBeInTheDocument();
    click(ptBR["admin.directory.copyAddress"]);
    expect(await screen.findByText(ptBR["admin.directory.addressCopied"])).toBeInTheDocument();
    expect(writeText).toHaveBeenCalledExactlyOnceWith(address);
    expect(screen.queryByText(ptBR["admin.directory.noDomain"])).not.toBeInTheDocument();
  });

  it("says that nobody can be provisioned without a proven domain", async () => {
    domainState = "pending";
    open();
    expect(await screen.findByText(ptBR["admin.directory.noDomain"])).toBeInTheDocument();
  });

  it.each(["api_keys.manage", "users.manage"] as const)(
    "is closed to who may not make a key (without %s)",
    async (lacks) => {
      open(meFixture({ permissions: admin.permissions.filter((one) => one !== lacks) }));
      await screen.findByRole("region", { name: ptBR["admin.sso.connection"] });
      expect(
        screen.queryByRole("region", { name: ptBR["admin.directory.title"] }),
      ).not.toBeInTheDocument();
      expect(asked.filter((path) => path.startsWith("/provisioning"))).toEqual([]);
    },
  );

  it("makes a key and shows it once", async () => {
    keys = [];
    open();
    expect(await screen.findByText(ptBR["admin.directory.none"])).toBeInTheDocument();
    await make();
    expect(await screen.findByText(SECRET)).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByRole("region", { name: ptBR["admin.apiKeys.made"] })).toHaveFocus();
    });
    expect(sent).toEqual([
      {
        method: "POST",
        path: "/api-keys",
        body: {
          name: ptBR["admin.directory.defaultName"],
          permissions: ["scim.provision"],
          expires_in_days: 365,
        },
      },
    ]);
    expect(await screen.findByText(ptBR["admin.directory.unused"])).toBeInTheDocument();
    click(ptBR["admin.apiKeys.kept"]);
    expect(screen.queryByText(SECRET)).not.toBeInTheDocument();
    expect(button(ptBR["admin.directory.replace"])).toHaveFocus();
  });

  it("asks for a name and a number of days", async () => {
    keys = [];
    open();
    fireEvent.click(await screen.findByRole("button", { name: ptBR["admin.directory.make"] }));
    fireEvent.change(screen.getByLabelText(ptBR["admin.apiKeys.name"]), { target: { value: " " } });
    fireEvent.change(screen.getByLabelText(ptBR["admin.apiKeys.days"]), {
      target: { value: "366" },
    });
    click(ptBR["admin.apiKeys.make"]);
    expect(await screen.findByText(ptBR["admin.apiKeys.noName"])).toBeInTheDocument();
    expect(screen.getByText(start(ptBR["admin.apiKeys.badDays"]))).toBeInTheDocument();
    expect(sent).toEqual([]);
  });

  it("keeps the key nowhere", async () => {
    keys = [];
    const router = open();
    await make();
    await screen.findByText(SECRET);
    const stored = () =>
      JSON.stringify([
        Object.entries(localStorage),
        Object.entries(sessionStorage),
        document.cookie,
        window.location.href,
        window.history.state,
        router.history.location,
      ]);
    expect(stored()).not.toContain(SECRET);
    for (const field of document.querySelectorAll("input"))
      expect(field.value).not.toContain(SECRET);
    await router.navigate({ to: "/" });
    await router.navigate({ to: PATH });
    await card();
    expect(document.documentElement.outerHTML).not.toContain(SECRET);
    expect(stored()).not.toContain(SECRET);
  });

  it("says that a key may have been made when the answer is lost", async () => {
    keys = [];
    refusal = "lost";
    open();
    await make();
    expect(await screen.findByText(ptBR["admin.directory.mayBeMade"])).toBeInTheDocument();
    expect(
      await screen.findByRole("button", {
        name: revokeOf(ptBR["admin.directory.defaultName"]),
      }),
    ).toBeInTheDocument(); // read again
    expect(sent).toHaveLength(1);
  });

  it("replaces a key and says when the directory uses the new one", async () => {
    open();
    await make(ptBR["admin.directory.replace"]);
    await screen.findByText(SECRET);
    click(ptBR["admin.apiKeys.kept"]);
    expect(await screen.findByText(ptBR["admin.directory.unused"])).toBeInTheDocument();
    expect(screen.getByText(ptBR["admin.directory.replaceAbout"])).toBeInTheDocument();
    const replace = button(ptBR["admin.directory.replace"]);
    expect(replace).toHaveAttribute("aria-disabled", "true");
    expect(replace).toHaveAccessibleDescription(ptBR["admin.directory.full"]);
    fireEvent.click(replace);
    expect(screen.queryByLabelText(ptBR["admin.apiKeys.days"])).not.toBeInTheDocument();

    keys = keys.map((one) => (one.id === "k-new" ? { ...one, last_used_at: at(0) } : one));
    click(ptBR["admin.directory.refresh"]);
    await waitFor(() => {
      expect(screen.queryByText(ptBR["admin.directory.unused"])).not.toBeInTheDocument();
    });
    expect(screen.getAllByText(start(ptBR["admin.directory.used"]))).toHaveLength(2);
  });

  it("asks before revoking, and says what follows", async () => {
    open();
    fireEvent.click(await screen.findByRole("button", { name: revokeOf("Entra") }));
    expect(screen.getByRole("form", { name: revokeOf("Entra") })).toHaveFocus();
    expect(screen.getByText(/^Revogar Entra\? É a única chave que funciona/)).toBeInTheDocument();
    click(ptBR["common.close"]);
    expect(button(revokeOf("Entra"))).toHaveFocus();
    expect(sent).toEqual([]);

    refusal = { code: "api_key_not_found", status: 404 };
    click(revokeOf("Entra"));
    click(ptBR["admin.apiKeys.revoke"]);
    expect(await screen.findByText(ptBR["admin.apiKeys.notFound"])).toBeInTheDocument();
    refusal = undefined;
    click(ptBR["admin.apiKeys.revoke"]);
    const done = await screen.findByText(/^Entra foi revogada/);
    await waitFor(() => {
      expect(done).toHaveFocus();
    });
    expect(sent.at(-1)).toEqual({ method: "DELETE", path: "/api-keys/k-old", body: undefined });
    expect(await screen.findByText(start(ptBR["admin.directory.ended"]))).toHaveRole("alert");
  });

  it("knows whether the other key is in use", () => {
    const old = key();
    const fresh = key({ id: "k-new", created_at: at(-3), last_used_at: null });
    const tested = { ...fresh, created_at: at(-0.01), last_used_at: at(0) };
    const used = { ...fresh, last_used_at: at(1.5) };
    expect(afterRevoking(old, [old])).toBe("only");
    expect(afterRevoking(old, [fresh, old])).toBe("needed");
    expect(afterRevoking(old, [tested, old])).toBe("needed"); // a test that nobody may have saved
    expect(afterRevoking({ ...old, last_used_at: null }, [tested, old])).toBe("needed");
    expect(afterRevoking(fresh, [fresh, old])).toBe("replaced");
    expect(afterRevoking(old, [used, old])).toBe("replaced");
    expect(afterRevoking(used, [used, old])).toBe("needed");
  });

  it("warns when no key works, with the day the last one ended, and when one ends soon", async () => {
    keys = [];
    ended = key({ expires_at: "2026-03-10T12:00:00Z" });
    open();
    expect(await screen.findByText(/^Nenhuma chave funciona desde 10\/03\/2026/)).toHaveRole(
      "alert",
    );
    keys = [key({ ends_soon: true })];
    click(ptBR["admin.directory.refresh"]);
    expect(await screen.findByText(ptBR["admin.directory.endsSoon"])).toBeInTheDocument();
  });

  it("lists who still has access and why, a page at a time", async () => {
    kept = [
      person(),
      person({ id: "p2", email: null, name: null, deleted: true, reason: "waiting" }),
      person({ id: "p3", email: "caio@example.test", reason: "of_a_newer_api" }),
    ];
    open();
    const table = await screen.findByRole("table", { name: ptBR["admin.directory.withAccess"] });
    const rows = within(table).getAllByRole("row");
    expect(rows[1]).toHaveTextContent("ana@example.testAna Souza");
    expect(rows[1]).toHaveTextContent(ptBR["admin.directory.reason.last_tenant_admin"]);
    expect(rows[2]).toHaveTextContent(ptBR["admin.directory.noAddress"]);
    expect(rows[2]).toHaveTextContent(ptBR["admin.directory.deleted"]);
    expect(rows[2]).toHaveTextContent(ptBR["admin.directory.reason.waiting"]);
    click(ptBR["common.more"]);
    expect(await screen.findByText("caio@example.test")).toBeInTheDocument();
    expect(screen.getByText(ptBR["admin.directory.reason.other"])).toBeInTheDocument();
    expect((await card()).getByText("1.234")).toBeInTheDocument();
    expect(screen.getByText(ptBR["admin.directory.limit"])).toBeInTheDocument();
  });

  it("says that nobody kept access, and when no call was recorded", async () => {
    keys = [key({ last_used_at: null })];
    open();
    expect(await screen.findByText(ptBR["admin.directory.nobody"])).toBeInTheDocument();
    expect(await screen.findByText(ptBR["admin.directory.never"])).toBeInTheDocument();
  });

  it("still shows the people to who may not see the keys", async () => {
    keysRefused = true;
    open();
    expect(await screen.findByText("1.234")).toBeInTheDocument();
    expect(await (await card()).findByRole("alert")).toBeInTheDocument();
    expect(screen.queryByText(ptBR["admin.directory.lastCall"])).not.toBeInTheDocument();
  });

  it("keeps an open form while it reads again", async () => {
    open();
    fireEvent.click(await screen.findByRole("button", { name: ptBR["admin.directory.replace"] }));
    const name = screen.getByLabelText(ptBR["admin.apiKeys.name"]);
    fireEvent.change(name, { target: { value: "Okta" } });
    click(ptBR["admin.directory.refresh"]);
    await waitFor(() => {
      expect(asked.filter((path) => path === "/provisioning/keys")).toHaveLength(2);
    });
    expect(name).toBeInTheDocument();
    expect(name).toHaveValue("Okta");
  });

  it("works with the keyboard alone: every control is a button or a field, in order", async () => {
    keys = [key({ id: "k-new", name: "New" }), key()];
    open();
    const region = await screen.findByRole("region", { name: ptBR["admin.directory.keys"] });
    const controls = within(region).getAllByRole("button");
    expect(controls.map((one) => one.getAttribute("aria-label") ?? one.textContent)).toEqual([
      revokeOf("New"),
      revokeOf("Entra"),
      ptBR["admin.directory.replace"],
    ]);
    for (const one of controls) {
      one.focus();
      expect(one).toHaveFocus(); // the one that is off too: it says why
    }
  });

  it.each(LOCALES)("has no accessibility violation in %s", async (locale) => {
    localStorage.setItem(LOCALE_STORAGE_KEY, locale);
    const words = catalogues[locale];
    kept = [person(), person({ id: "p2", deleted: true, reason: "managed_member" })];
    open({ ...admin, locale });
    await screen.findByRole("table", { name: words["admin.directory.withAccess"] });
    fireEvent.click(await screen.findByRole("button", { name: words["admin.directory.replace"] }));
    expect(await axeViolations()).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: words["admin.apiKeys.make"] }));
    await screen.findByText(SECRET);
    expect(await axeViolations()).toEqual([]);
  });
});
