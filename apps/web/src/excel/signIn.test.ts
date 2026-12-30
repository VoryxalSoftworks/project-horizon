import { cleanup, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AUTHORIZE, fakeProvider, LOGOUT, type FakeProvider } from "@horizon/web-kit/testing";

import { isOfIssuer, runDialog } from "./dialog";
import { DIALOG_PATH, paneSession, type PaneSession } from "./signIn";
import { emptyWorkbook, installStandIn } from "./standIn";
import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { ptBR } from "../test/intl";
import {
  button,
  config,
  giveReason,
  officeDialog,
  openPane,
  press,
  readPlan,
  typeIn,
} from "./testing";

let provider: FakeProvider;
let dialog: ReturnType<typeof officeDialog>;
let pane: PaneSession;

beforeEach(() => {
  sessionStorage.clear();
  localStorage.clear();
  installStandIn(emptyWorkbook());
  provider = fakeProvider();
  dialog = officeDialog(provider);
  pane = paneSession(config);
});
afterEach(() => {
  pane.session.close();
});

const asked = () =>
  dialog.addresses
    .filter((one) => one.startsWith(AUTHORIZE))
    .map((one) => new URL(one).searchParams);

describe("the sign-in of the pane", () => {
  it("exchanges the code in the pane", async () => {
    await pane.signIn();
    expect(pane.session.signedIn).toBe(true);
    expect(dialog.open).toBe(false);
    const [request] = provider.tokenRequests;
    expect(provider.tokenRequests).toHaveLength(1);
    expect(Object.fromEntries(request ?? [])).toMatchObject({
      grant_type: "authorization_code",
      client_id: "horizon-web",
      code: "the-code",
      redirect_uri: window.location.origin + DIALOG_PATH,
    });
    expect(asked()[0]?.get("code_challenge_method")).toBe("S256");
    // The verifier is the pane's alone.
    const verifier = request?.get("code_verifier") ?? "";
    expect(verifier).not.toBe("");
    expect([...dialog.addresses, ...dialog.messages].join()).not.toContain(verifier);
  });

  it("no token in storage, in the workbook, in a message or in an address", async () => {
    localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
    // A plan read and a cell sent: the workbook has all that the pane writes in it.
    const scene = openPane();
    try {
      await readPlan(scene);
      typeIn(scene.book, "BEB", 1200);
      await press(ptBR["excel.sheet.review"]);
      await button("Enviar 1 mudança");
      giveReason("Campanha");
      await press("Enviar 1 mudança");
      await screen.findByText(ptBR["excel.sheet.refreshed"]);
      expect(scene.api.sent).toHaveLength(1);
      await press(ptBR["auth.signOut"]);
      await vi.waitFor(() => {
        expect(scene.dialog.addresses.at(-1)?.startsWith(LOGOUT)).toBe(true);
      });
      expect(scene.provider.issued).not.toHaveLength(0);
      expect(Object.keys(scene.book.parts)).toHaveLength(1);
      const everywhere = JSON.stringify([
        Object.entries(sessionStorage),
        Object.entries(localStorage),
        document.cookie,
        scene.book,
        scene.dialog.messages,
        scene.dialog.addresses,
      ]);
      for (const token of scene.provider.issued) expect(everywhere).not.toContain(token);
    } finally {
      cleanup();
      scene.pane.session.close();
    }
  });

  it("refuses a state that is not its own", async () => {
    dialog.instead = (url) => {
      const back = provider.follow(url);
      back.searchParams.set("state", "of-somebody-else");
      return back.href;
    };
    await expect(pane.signIn()).rejects.toMatchObject({ reason: "refused" });
    expect(provider.tokenRequests).toHaveLength(0);
    expect(pane.session.signedIn).toBe(false);
  });

  it("asks for one organization of several", async () => {
    provider.organizations = ["acme", "beta"];
    provider.choice = "beta";
    await pane.signIn();
    expect(asked().map((one) => one.get("scope"))).toEqual([
      "openid profile organization:*",
      "openid profile organization",
    ]);
    // The same dialog went on: Office shows one at a time.
    expect(dialog.addresses.filter((one) => new URL(one).searchParams.has("to"))).toHaveLength(1);
    expect(pane.session.signedIn).toBe(true);
  });

  it("opens another dialog for it where Office cannot tell the first one anything", async () => {
    Object.assign(Office.context.requirements, { isSetSupported: () => false });
    provider.organizations = ["acme", "beta"];
    provider.choice = "beta";
    await pane.signIn();
    expect(dialog.addresses.filter((one) => new URL(one).searchParams.has("to"))).toHaveLength(2);
    expect(pane.session.signedIn).toBe(true);
  });

  it("leads a company's people to their own provider", async () => {
    await pane.signIn("acme");
    expect(asked()[0]?.get("kc_idp_hint")).toBe("acme");
  });

  it("ends when the dialog is closed, and can start again", async () => {
    dialog.instead = () => undefined;
    const first = pane.signIn();
    await vi.waitFor(() => {
      expect(asked()).toHaveLength(1);
    });
    dialog.closeIt();
    await expect(first).rejects.toMatchObject({ reason: "refused" });
    await pane.signIn();
    expect(pane.session.signedIn).toBe(true);
  });

  it("takes no message from another origin", async () => {
    dialog.instead = () => undefined;
    const displayDialogAsync = Office.context.ui.displayDialogAsync.bind(Office.context.ui);
    let say: ((event: object) => void) | undefined;
    Object.assign(Office.context.ui, {
      displayDialogAsync: (
        url: string,
        options: object,
        done: (result: { value: { addEventHandler: unknown } }) => void,
      ) => {
        displayDialogAsync(url, options as Office.DialogOptions, (result) => {
          const { value } = result as unknown as { value: { addEventHandler: unknown } };
          value.addEventHandler = (type: string, handler: (event: object) => void) => {
            if (type === "dialogMessageReceived") say = handler;
          };
          done({ ...result, value });
        });
      },
    });
    void pane.signIn().catch(() => undefined);
    await vi.waitFor(() => {
      expect(asked()).toHaveLength(1);
    });
    const search = provider.follow(dialog.addresses.at(-1) ?? "").search;
    say?.({ message: JSON.stringify({ search }), origin: "https://evil.example" });
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(provider.tokenRequests).toHaveLength(0);
    say?.({ message: JSON.stringify({ search }), origin: window.location.origin });
    await vi.waitFor(() => {
      expect(pane.session.signedIn).toBe(true);
    });
  });
});

describe("the page of the dialog", () => {
  const issuer = { issuer: "https://id.example.com/realms/horizon" };
  it.each([
    ["https://id.example.com/realms/horizon/protocol/openid-connect/auth?x=1", true],
    ["https://evil.example/realms/horizon/protocol/openid-connect/auth", false],
    ["https://id.example.com.evil.example/realms/horizon/protocol/openid-connect/auth", false],
    ["https://id.example.com@evil.example/realms/horizon/protocol/openid-connect/auth", false],
    ["https://a:b@id.example.com/realms/horizon/protocol/openid-connect/auth", false],
    ["http://id.example.com/realms/horizon/protocol/openid-connect/auth", false],
    ["https://id.example.com/realms/other/protocol/openid-connect/auth", false],
    ["https://id.example.com/realms/horizon/../other/protocol/openid-connect/auth", false],
    ["javascript:alert(1)", false],
    ["/realms/horizon", false],
  ])("goes to %s: %s", async (to, does) => {
    expect(isOfIssuer(to, issuer)).toBe(does);
    const open = vi.fn();
    const here = new URL(DIALOG_PATH, window.location.origin);
    here.searchParams.set("to", to);
    await runDialog(here, open, () => Promise.resolve(issuer));
    expect(open).toHaveBeenCalledTimes(does ? 1 : 0);
    if (does) expect(open).toHaveBeenCalledWith(to); // rebuilt from the issuer's origin, and the same
  });
});
