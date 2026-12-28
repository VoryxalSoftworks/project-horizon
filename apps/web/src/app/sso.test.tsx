/** The company sign-in screen inside the app, against an API that ends each change on the second read. */
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { Session } from "../auth/session";
import type { Connection, Domain, Sso } from "../features/admin/sso/api";
import { READ_MS, READS } from "../features/admin/outcome";
import { catalogues, LOCALE_STORAGE_KEY, LOCALES } from "../i18n/locales";
import { openApp } from "../test/app";
import { axeViolations } from "../test/axe";
import { ptBR } from "../test/intl";
import { apiFor, meFixture } from "../test/me";
import { fakeProvider, type FakeProvider } from "../test/provider";

const PATH = "/admin/sso";
const SECRET = "synthetic-client-secret";
const DIRECTORY = "00000000-0000-4000-8000-000000000001";
const PEM = "-----BEGIN CERTIFICATE-----\nc3ludGhldGlj\n-----END CERTIFICATE-----";
const admin = meFixture({ roles: ["tenant-admin"], permissions: ["data.read", "sso.manage"] });

function domain(change: Partial<Domain> = {}): Domain {
  return {
    id: "d1",
    name: "acme.com",
    state: "proven",
    error_code: null,
    record_name: "_horizon-verification.acme.com",
    record_value: "horizon-verification=0123",
    proven_at: null,
    ...change,
  };
}

function connection(change: Partial<Connection> = {}): Connection {
  return {
    provider: "entra",
    client_id: "app",
    directory_id: DIRECTORY,
    host: null,
    entity_id: null,
    sign_in_url: null,
    certificates: [],
    email_attribute: null,
    groups_attribute: null,
    first_name_attribute: null,
    last_name_attribute: null,
    client_secret_ends_on: "2027-03-31",
    client_secret_ends_soon: false,
    groups: [{ group: "g-planners", role: "demand-planner" }],
    enabled: true,
    status: "done",
    error_code: null,
    ...change,
  };
}

let provider: FakeProvider;
let session: Session;
let sso: Sso;
let version: string;
/** What the identity worker makes of a change. */
let ended: (now: Sso) => Sso;
let refusal: { code: string; status: number } | undefined;
let sent: { method: string; path: string; match: string | null; body: unknown }[];
let reads: number; // since the last change

function open(me = admin) {
  provider.api = async (request) => {
    const path = new URL(request.url).pathname.replace("/api/v1", "");
    if (!path.startsWith("/sso")) return apiFor(me)(request);
    if (request.method === "GET") {
      reads += 1;
      if (reads === 2) sso = ended(sso);
      return Response.json(sso, { headers: { ETag: version } });
    }
    const text = await request.clone().text();
    sent.push({
      method: request.method,
      path,
      match: request.headers.get("If-Match"),
      body: text === "" ? undefined : (JSON.parse(text) as unknown),
    });
    if (refusal !== undefined)
      return Response.json({ code: refusal.code }, { status: refusal.status });
    if (path === "/sso/domains") {
      const added = domain({ id: "d2", name: "novo.com", state: "pending" });
      sso = { ...sso, domains: [...sso.domains, added] };
      return Response.json(added, { status: 201 });
    }
    reads = 0;
    if (path.endsWith(":verify")) {
      sso = { ...sso, domains: sso.domains.map((each) => ({ ...each, state: "checking" })) };
      return Response.json(sso.domains[0], { status: 202 });
    }
    if (request.method === "PUT")
      sso = { ...sso, connection: { ...(sso.connection ?? connection()), status: "running" } };
    return new Response(null, { status: 202, headers: { "Content-Length": "0" } });
  };
  return openApp(PATH, session);
}

const wait = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
const button = (name: string) => screen.getByRole("button", { name });
const click = (name: string) => {
  fireEvent.click(button(name));
};
const field = (name: string) => screen.getByLabelText(ptBR[`admin.sso.field.${name}` as never]);
const write = (name: string, value: string) => {
  fireEvent.change(field(name), { target: { value } });
};
const onDomain = (action: "verify" | "remove", name = "acme.com") =>
  `${ptBR[`admin.sso.domain.${action}`]}: ${name}`;
const save = () => {
  click(ptBR["admin.sso.save"]);
};
/** Opens the form of the connection. */
async function edit(action = ptBR["admin.sso.edit"]) {
  fireEvent.click(await screen.findByRole("button", { name: action }));
  await screen.findByRole("form", { name: ptBR["admin.sso.connection"] });
}

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  provider = fakeProvider();
  session = new Session();
  sso = {
    sign_in_path: "/sso/acme",
    redirect_uri: "https://id.example.test/realms/horizon/broker/acme/endpoint",
    entity_id: "https://id.example.test/realms/horizon",
    domains: [domain()],
    connection: connection(),
  };
  version = '"3"';
  ended = (now) => ({
    ...now,
    connection: now.connection === null ? null : { ...now.connection, status: "done" },
  });
  refusal = undefined;
  sent = [];
  reads = 2;
});

afterEach(() => {
  vi.useRealTimers();
  session.close();
  localStorage.clear();
});

describe("the company sign-in screen", () => {
  it("is closed to who may not manage it", async () => {
    open(meFixture({ permissions: ["data.read", "users.manage"] }));
    expect(
      await screen.findByRole("heading", { name: ptBR["access.denied.title"] }),
    ).toBeInTheDocument();
    expect(provider.apiRequests.some(({ url }) => url.includes("/v1/sso"))).toBe(false);
  });

  it("shows what to register for OIDC and for SAML, and the address to sign in at", async () => {
    open();
    const card = within(
      await screen.findByRole("region", { name: ptBR["admin.sso.register.title"] }),
    );
    expect(card.getByText(`${window.location.origin}/sso/acme`)).toBeInTheDocument();
    expect(card.getByText(sso.redirect_uri ?? "")).toBeInTheDocument();
    expect(card.getByText(sso.entity_id ?? "")).toBeInTheDocument();
  });

  it("adds a domain, shows its record and proves it", async () => {
    sso = { ...sso, domains: [], connection: null };
    open();
    fireEvent.click(await screen.findByRole("button", { name: ptBR["admin.sso.domain.add"] }));
    const form = within(screen.getByRole("form", { name: ptBR["admin.sso.domain.add"] }));
    const name = form.getByLabelText(ptBR["admin.sso.domain.name"]);
    const add = form.getByRole("button", { name: ptBR["admin.sso.domain.add"] });
    fireEvent.change(name, { target: { value: "not a domain" } });
    fireEvent.click(add);
    expect(await form.findByText(ptBR["admin.sso.domain.invalid"])).toBeInTheDocument();
    await wait(0);
    fireEvent.change(name, { target: { value: " Novo.com " } });
    fireEvent.click(add);
    expect(await screen.findByText("_horizon-verification.acme.com")).toBeInTheDocument();
    expect(screen.getByText("horizon-verification=0123")).toBeInTheDocument();
    expect(sent).toMatchObject([
      { method: "POST", path: "/sso/domains", body: { name: "novo.com" } },
    ]);

    ended = (now) => ({ ...now, domains: [domain({ id: "d2", name: "novo.com" })] });
    click(onDomain("verify", "novo.com"));
    expect(await screen.findByText(ptBR["admin.change.working"])).toBeInTheDocument();
    await wait(READ_MS * 2 + 50);
    expect(sent.at(-1)?.path).toBe("/sso/domains/d2:verify");
    expect(await screen.findByText(ptBR["admin.sso.domain.proven"])).toBeInTheDocument();
    expect(screen.getByText(ptBR["admin.change.done"])).toBeInTheDocument();
    expect(screen.queryByText("horizon-verification=0123")).not.toBeInTheDocument();
  });

  it("adds a domain while a change is followed, and still says how that ended", async () => {
    sso = { ...sso, domains: [domain({ state: "pending" })] };
    ended = (now) => now; // the check goes on
    open();
    fireEvent.click(await screen.findByRole("button", { name: ptBR["admin.sso.domain.add"] }));
    const form = within(screen.getByRole("form", { name: ptBR["admin.sso.domain.add"] }));
    click(onDomain("verify"));
    await screen.findByText(ptBR["admin.change.working"]);
    fireEvent.change(form.getByLabelText(ptBR["admin.sso.domain.name"]), {
      target: { value: "novo.com" },
    });
    fireEvent.click(form.getByRole("button", { name: ptBR["admin.sso.domain.add"] }));
    expect(await screen.findByText("novo.com")).toBeInTheDocument();
    sso = { ...sso, domains: sso.domains.map((each) => ({ ...each, state: "proven" })) };
    await wait(READ_MS * 3);
    expect(await screen.findByText(ptBR["admin.change.done"])).toBeInTheDocument();
    expect(button(onDomain("remove"))).toBeEnabled();
  });

  it("asks for the last day of a new secret again", async () => {
    open();
    await edit();
    expect(field("secretEndsOn")).toHaveValue("2027-03-31");
    write("clientSecret", SECRET);
    expect(field("secretEndsOn")).toHaveValue("");
  });

  it("says why a domain was not proven and why a change failed", async () => {
    sso = {
      ...sso,
      domains: [domain({ state: "pending" })],
      connection: connection({ status: "failed", error_code: "sso_needs_local_admin" }),
    };
    open();
    expect(
      await screen.findByText(ptBR["admin.sso.error.sso_needs_local_admin"]),
    ).toBeInTheDocument();
    ended = (now) => ({
      ...now,
      domains: [domain({ state: "pending", error_code: "sso_domain_not_proven" })],
    });
    click(onDomain("verify"));
    await wait(READ_MS * 2 + 50);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["admin.sso.error.sso_domain_not_proven"],
    );
  });

  it("removes a domain only after a confirmation, and keeps it open when the API refuses", async () => {
    refusal = { code: "sso_domain_in_use", status: 409 };
    open();
    fireEvent.click(await screen.findByRole("button", { name: onDomain("remove") }));
    expect(sent).toEqual([]);
    const form = within(screen.getByRole("form", { name: onDomain("remove") }));
    fireEvent.click(form.getByRole("button", { name: ptBR["admin.sso.domain.remove"] }));
    expect(await form.findByText(ptBR["admin.sso.error.sso_domain_in_use"])).toBeInTheDocument();
    expect(sent).toMatchObject([{ method: "DELETE", path: "/sso/domains/d1" }]);
  });

  const secret = () => {
    write("clientId", "app");
    write("clientSecret", SECRET);
  };
  it.each([
    [
      "entra",
      () => {
        secret();
        write("directoryId", DIRECTORY);
        write("secretEndsOn", "2028-01-31");
      },
      {
        provider: "entra",
        directory_id: DIRECTORY,
        client_id: "app",
        client_secret: SECRET,
        client_secret_ends_on: "2028-01-31",
      },
    ],
    ["google", secret, { provider: "google", client_id: "app", client_secret: SECRET }],
    [
      "okta",
      () => {
        secret();
        write("host", "acme.okta.com");
      },
      {
        provider: "okta",
        host: "acme.okta.com",
        client_id: "app",
        client_secret: SECRET,
        client_secret_ends_on: null,
      },
    ],
    [
      "saml",
      () => {
        write("entityId", "https://idp.acme.com");
        write("signInUrl", "https://idp.acme.com/sso");
        write("added", PEM);
      },
      {
        provider: "saml",
        entity_id: "https://idp.acme.com",
        sign_in_url: "https://idp.acme.com/sso",
        certificates: [PEM],
        email_attribute: "email",
        groups_attribute: "groups",
        first_name_attribute: "firstName",
        last_name_attribute: "lastName",
      },
    ],
  ] as const)("connects %s", async (name, fill, body) => {
    sso = { ...sso, connection: null };
    version = '"0"';
    ended = (now) => ({ ...now, connection: connection({ provider: name, groups: [] }) });
    open();
    await edit(ptBR["admin.sso.connect"]);
    fireEvent.change(field("provider"), { target: { value: name } });
    save(); // nothing is filled in yet
    expect((await screen.findAllByText(ptBR["admin.sso.flaw.missing"])).length).toBeGreaterThan(0);
    await wait(0);
    fill();
    save();
    await waitFor(() => {
      expect(sent).toEqual([
        {
          method: "PUT",
          path: "/sso/connection",
          match: '"0"',
          body: { provider: body, groups: [], enabled: true },
        },
      ]);
    });
    await wait(READ_MS * 2 + 50);
    expect(await screen.findByText(ptBR["admin.sso.connection.on"])).toBeInTheDocument();
  });

  it("forgets the client secret once it is sent", async () => {
    const router = open();
    await edit();
    expect(field("clientSecret")).toHaveValue("");
    expect(field("clientSecret")).toHaveAttribute("type", "password");
    write("clientSecret", SECRET);
    save();
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    await wait(READ_MS * 2 + 50);
    const kept = JSON.stringify([Object.entries(localStorage), Object.entries(sessionStorage)]);
    expect(document.documentElement.outerHTML + kept + router.state.location.href).not.toContain(
      SECRET,
    );
    await edit();
    expect(field("clientSecret")).toHaveValue("");
  });

  it("maps groups to roles, and says why Google has none", async () => {
    open();
    await edit();
    click(ptBR["admin.sso.groups.add"]);
    fireEvent.change(screen.getByLabelText("Grupo 2"), { target: { value: "g-admins" } });
    fireEvent.change(screen.getByLabelText("Papel do grupo 2"), {
      target: { value: "tenant-admin" },
    });
    save();
    expect(await screen.findByText(ptBR["admin.sso.confirm.pairs"])).toBeInTheDocument();
    expect(sent).toEqual([]);
    await wait(0);
    click(ptBR["admin.sso.saveAndSignOut"]);
    await waitFor(() => {
      expect(sent).toMatchObject([
        {
          match: '"3"',
          body: {
            groups: [
              { group: "g-planners", role: "demand-planner" },
              { group: "g-admins", role: "tenant-admin" },
            ],
          },
        },
      ]);
    });
    await wait(READ_MS * 2 + 50);
    await edit();
    fireEvent.change(field("provider"), { target: { value: "google" } });
    expect(screen.getByText(ptBR["admin.sso.groups.google"])).toBeInTheDocument();
    expect(screen.queryByLabelText("Grupo 1")).not.toBeInTheDocument();
  });

  it("switches the connection on and off without asking for the secret again", async () => {
    ended = (now) => ({ ...now, connection: connection({ enabled: false }) });
    open();
    fireEvent.click(await screen.findByRole("button", { name: ptBR["admin.sso.switchOff"] }));
    expect(screen.getByText(ptBR["admin.sso.switchOff.about"])).toBeInTheDocument();
    expect(sent).toEqual([]); // it signs people out: asked before
    click(ptBR["admin.sso.switchOff.confirm"]);
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    const same = {
      provider: {
        provider: "entra",
        client_id: "app",
        directory_id: DIRECTORY,
        client_secret_ends_on: "2027-03-31",
      },
      groups: [{ group: "g-planners", role: "demand-planner" }],
    };
    expect(sent[0]?.body).toEqual({ ...same, enabled: false });
    await wait(READ_MS * 2 + 50);
    expect(await screen.findByText(ptBR["admin.sso.connection.off"])).toBeInTheDocument();
    click(ptBR["admin.sso.switchOn"]);
    await waitFor(() => {
      expect(sent[1]?.body).toEqual({ ...same, enabled: true });
    });
  });

  it("sends a new certificate next to the one there is, and leaves one out", async () => {
    const certificate = {
      certificate: "b2xk",
      ends_at: "2027-01-10T12:00:00Z",
      ends_soon: true,
    };
    sso = {
      ...sso,
      connection: connection({
        provider: "saml",
        client_id: null,
        directory_id: null,
        client_secret_ends_on: null,
        entity_id: "https://idp.acme.com",
        sign_in_url: "https://idp.acme.com/sso",
        certificates: [certificate],
        groups: [],
      }),
    };
    open();
    expect(await screen.findByText(ptBR["admin.sso.endsSoon"])).toBeInTheDocument();
    expect(screen.getByText(/10\/01\/2027/)).toBeInTheDocument();
    await edit();
    write("added", `${PEM}\n${PEM}`);
    save();
    expect(await screen.findByText(ptBR["admin.sso.flaw.tooMany"])).toBeInTheDocument();
    await wait(0);
    write("added", PEM);
    save();
    await waitFor(() => {
      expect(sent).toMatchObject([{ body: { provider: { certificates: ["b2xk", PEM] } } }]);
    });
    await wait(READ_MS * 2 + 50);
    await edit();
    fireEvent.click(screen.getByRole("checkbox", { name: /10\/01\/2027/ }));
    write("added", PEM);
    save();
    await waitFor(() => {
      expect(sent[1]).toMatchObject({ body: { provider: { certificates: [PEM] } } });
    });
  });

  it("reads again when somebody else changed it first", async () => {
    open();
    await edit();
    write("clientId", "mine");
    write("clientSecret", SECRET);
    refusal = { code: "precondition_failed", status: 412 };
    sso = { ...sso, connection: connection({ client_id: "theirs" }) };
    version = '"4"';
    save();
    expect(
      await screen.findByText(ptBR["admin.sso.error.precondition_failed"]),
    ).toBeInTheDocument();
    await waitFor(() => {
      expect(field("clientId")).toHaveValue("theirs");
    });
    expect(field("clientSecret")).toHaveValue("");
  });

  it("stops waiting for a change that does not end", async () => {
    ended = (now) => ({ ...now, connection: connection({ status: "running" }) });
    open();
    await edit();
    save();
    await screen.findByText(ptBR["admin.change.working"]);
    await wait(READ_MS * (READS + 2));
    expect(await screen.findByText(ptBR["admin.change.slow"])).toBeInTheDocument();
    const asked = reads;
    await wait(READ_MS * 5);
    expect(reads).toBe(asked);
  });

  it.each(LOCALES)("has no accessibility violation in %s", async (locale) => {
    localStorage.setItem(LOCALE_STORAGE_KEY, locale);
    const words = catalogues[locale];
    sso = { ...sso, domains: [domain(), domain({ id: "d2", name: "b.com", state: "pending" })] };
    open({ ...admin, locale });
    expect(
      await screen.findByRole("heading", { name: words["admin.sso.title"] }),
    ).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("button", { name: words["admin.sso.edit"] }));
    expect(await axeViolations()).toEqual([]);
    fireEvent.change(screen.getByLabelText(words["admin.sso.field.provider"]), {
      target: { value: "saml" },
    });
    fireEvent.click(screen.getByRole("button", { name: words["admin.sso.save"] }));
    await screen.findAllByText(words["admin.sso.flaw.missing"]);
    expect(await axeViolations()).toEqual([]);
  });
});
