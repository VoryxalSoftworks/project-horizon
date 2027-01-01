/** The notification screens inside the app, against an API that keeps what is read and chosen. */
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import type { components } from "@horizon/api-client-ts";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Session } from "@horizon/web-kit/session";
import { axeViolations, fakeProvider, type FakeProvider } from "@horizon/web-kit/testing";

import { catalogues, LOCALE_STORAGE_KEY, LOCALES } from "../i18n/locales";
import { openApp } from "../test/app";
import { ptBR } from "../test/intl";
import { apiFor, meFixture } from "../test/me";

type Notification = components["schemas"]["NotificationOut"];
type Preference = components["schemas"]["Preference"];

const RUN = "0b1c2d3e-0000-4000-8000-000000000001";
const MINUTE = 60_000;

function notification(change: Partial<Notification>): Notification {
  return {
    id: "n-1",
    kind: "run_completed",
    run_id: RUN,
    plan_version_id: null,
    comment_id: null,
    sop_cycle_id: null,
    sop_stage: null,
    sop_task_id: null,
    calculation_id: null,
    scope: "demand-weekly",
    created_at: "2026-12-24T12:00:00Z",
    read_at: null,
    ...change,
  };
}

let provider: FakeProvider;
let session: Session;
let list: Notification[];
let unread: number | undefined; // instead of what the list holds
let preferences: Preference[];
let sent: { path: string; body: unknown }[];
let refused: string | undefined; // the paths that end so answer 503
let counted: number;

function open(path: string, me = meFixture()) {
  const others = apiFor(me);
  provider.api = async (request) => {
    const { pathname, searchParams } = new URL(request.url);
    const called = pathname.replace("/api/v1", "");
    if (called === "/notifications/unread-count") counted += 1;
    if (request.method !== "GET") {
      const text = await request.clone().text();
      sent.push({ path: called, body: text === "" ? undefined : JSON.parse(text) });
    }
    if (refused !== undefined && called.endsWith(refused))
      return Response.json({ code: "busy" }, { status: 503 });
    if (called === "/notifications/unread-count")
      return Response.json({
        unread: unread ?? list.filter((one) => one.read_at === null).length,
      });
    if (called === "/me/notification-preferences") {
      if (request.method === "PUT")
        ({ preferences } = (await request.json()) as { preferences: Preference[] });
      return Response.json({ preferences });
    }
    if (called === "/notifications") {
      const from = Number(searchParams.get("cursor") ?? 0);
      const to = from + 50;
      return Response.json({
        items: list.slice(from, to),
        next_cursor: to < list.length ? String(to) : null,
      });
    }
    if (called.endsWith(":read")) {
      const id = called.slice("/notifications/".length, -":read".length);
      list = list.map((one) => (one.id === id ? { ...one, read_at: "2026-12-25T12:00:00Z" } : one));
      return new Response(null, { status: 204 });
    }
    if (called.startsWith("/forecast-runs/"))
      return Response.json({ code: "run_not_found" }, { status: 404 }); // its page says so, inside the shell
    return others(request);
  };
  return openApp(path, session);
}

/** The link in the header: its name says how many are unread. */
const bell = async (count: number) =>
  within(await screen.findByRole("banner")).findByRole("link", {
    name: `${ptBR["notifications.title"]}, ${count === 1 ? "1 não lida" : `${String(count)} não lidas`}`,
  });
const plainBell = async () =>
  within(await screen.findByRole("banner")).findByRole("link", {
    name: ptBR["notifications.title"],
  });
const linkOf = (scope: string) =>
  screen.findByRole("link", { name: `${ptBR["notifications.kind.run_completed"]}: ${scope}` });
const box = (kind: Preference["kind"], channel: "inApp" | "mail") =>
  within(screen.getByRole("group", { name: ptBR[`notifications.kind.${kind}`] })).getByRole(
    "checkbox",
    { name: ptBR[`notifications.preferences.${channel}`] },
  );
const save = () => {
  fireEvent.click(screen.getByRole("button", { name: ptBR["notifications.preferences.save"] }));
};

function setHidden(hidden: boolean) {
  Object.defineProperty(document, "hidden", { configurable: true, value: hidden });
  document.dispatchEvent(new Event("visibilitychange"));
}
/** Lets the requests under way be answered, and the answers be shown. */
const settle = () => act(() => new Promise((resolve) => setTimeout(resolve, 50)));
const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  provider = fakeProvider();
  session = new Session();
  list = [notification({}), notification({ id: "n-2", kind: "run_failed", scope: "demand-daily" })];
  unread = undefined;
  preferences = [
    { kind: "run_completed", in_app: true, mail: true },
    { kind: "run_failed", in_app: true, mail: true },
  ];
  sent = [];
  refused = undefined;
  counted = 0;
});

afterEach(() => {
  vi.useRealTimers();
  Reflect.deleteProperty(document, "hidden");
  session.close();
  localStorage.clear();
});

const ssoAdmin = meFixture({ roles: ["tenant-admin"], permissions: ["data.read", "sso.manage"] });

const ENDING = ["sso_ending", "scim_key_ending"] as const;

describe("the notice that a certificate, a secret or the directory's key ends", () => {
  it.each(ENDING)("%s opens the settings, with the day in the user's format", async (kind) => {
    list = [notification({ kind, run_id: null, scope: "2027-03-01" })];
    const router = open("/notifications", ssoAdmin);
    fireEvent.click(
      await screen.findByRole("link", {
        name: `${ptBR[`notifications.kind.${kind}`]}: 01/03/2027`,
      }),
    );
    await waitFor(() => {
      expect(router.state.location.pathname).toBe("/admin/sso");
    });
  });

  it.each([true, false])(
    "their preferences show only to who manages sign-in (%s)",
    async (manages) => {
      preferences = [...preferences, ...ENDING.map((kind) => ({ kind, in_app: true, mail: true }))];
      open("/notifications/preferences", manages ? ssoAdmin : meFixture());
      await screen.findByRole("group", { name: ptBR["notifications.kind.run_failed"] });
      for (const kind of ENDING)
        expect(
          screen.queryAllByRole("group", { name: ptBR[`notifications.kind.${kind}`] }),
        ).toHaveLength(manages ? 1 : 0);
    },
  );
});

describe("the notices of support access", () => {
  it.each(["support_requested", "support_opened"] as const)(
    "%s opens the screen that answers and ends it",
    async (kind) => {
      list = [notification({ kind, run_id: null, scope: "support" })];
      const router = open("/notifications", meFixture({ permissions: ["support_access.manage"] }));
      fireEvent.click(
        await screen.findByRole("link", { name: ptBR[`notifications.kind.${kind}`] }),
      );
      await waitFor(() => {
        expect(router.state.location.pathname).toBe("/admin/support-access");
      });
    },
  );
});

describe("the notice that a scheduled forecast did not start", () => {
  it("names the scope and opens the list of forecasts", async () => {
    list = [notification({ kind: "schedule_missed", run_id: null, scope: "demand-weekly" })];
    open("/notifications");
    const link = await screen.findByRole("link", {
      name: `${ptBR["notifications.kind.schedule_missed"]}: demand-weekly`,
    });
    expect(link).toHaveAttribute("href", "/forecast-runs");
  });

  it("has a preference for whoever gets those of a run", async () => {
    preferences = [...preferences, { kind: "schedule_missed", in_app: true, mail: true }];
    open("/notifications/preferences");
    await screen.findByRole("group", { name: ptBR["notifications.kind.schedule_missed"] });
    fireEvent.click(box("schedule_missed", "mail"));
    save();
    await waitFor(() => {
      expect(preferences).toContainEqual({ kind: "schedule_missed", in_app: true, mail: false });
    });
  });
});

describe("the notices of a deadline", () => {
  it.each([
    ["plan-1", "/plans/plan-1"],
    [null, "/plans"], // of a cycle that has no plan yet
  ])("of the plan %s opens %s", async (planId, href) => {
    list = [
      notification({
        kind: "deadline_soon",
        run_id: null,
        plan_version_id: planId,
        sop_cycle_id: "cycle-1",
        sop_stage: "supply",
        scope: "default",
      }),
    ];
    open("/notifications");
    const link = await screen.findByRole("link", {
      name: `${ptBR["notifications.kind.deadline_soon"]}: default`,
    });
    expect(link).toHaveAttribute("href", href);
  });
});

describe("the notice of urgent purchases", () => {
  const planner = meFixture({ permissions: ["data.read", "recommendations.manage"] });

  it("links urgent purchases to their list", async () => {
    list = [
      notification({
        kind: "urgent_purchases",
        run_id: null,
        calculation_id: RUN,
        scope: "purchases",
      }),
    ];
    open("/notifications", planner);
    const link = await screen.findByRole("link", {
      name: ptBR["notifications.kind.urgent_purchases"],
    });
    expect(link).toHaveAttribute("href", "/purchases");
  });

  it.each([true, false])(
    "its preference shows only to who decides on purchases (%s)",
    async (decides) => {
      preferences = [...preferences, { kind: "urgent_purchases", in_app: true, mail: true }];
      open("/notifications/preferences", decides ? planner : meFixture());
      await screen.findByRole("group", { name: ptBR["notifications.kind.run_failed"] });
      expect(
        screen.queryAllByRole("group", { name: ptBR["notifications.kind.urgent_purchases"] }),
      ).toHaveLength(decides ? 1 : 0);
    },
  );
});

describe("the unread count in the shell", () => {
  it("a notice of a comment opens it, on its plan", async () => {
    list = [
      notification({
        kind: "comment_mention",
        run_id: null,
        plan_version_id: "plan-1",
        comment_id: RUN,
      }),
    ];
    open("/notifications");
    const link = await screen.findByRole("link", { name: /Um comentário menciona você/ });
    expect(link).toHaveAttribute("href", `/plans/plan-1?comment=${RUN}`);
  });

  it("shows how many are unread in the shell", async () => {
    unread = 1234;
    open("/");
    await screen.findByRole("heading", { name: ptBR["home.title"] });
    const link = await within(screen.getByRole("banner")).findByRole("link", {
      name: `${ptBR["notifications.title"]}, 1.234 não lidas`,
    });
    expect(link).toHaveTextContent("1.234");
    expect(await axeViolations()).toEqual([]);
  });

  it("shows no number at zero, or when the count cannot be read", async () => {
    list = [];
    open("/");
    await screen.findByRole("heading", { name: ptBR["home.title"] });
    await waitFor(() => {
      expect(counted).toBe(1);
    });
    await settle();
    expect(await plainBell()).toHaveTextContent(/^Notificações$/);

    cleanup();
    refused = "/unread-count";
    open("/");
    await waitFor(() => {
      expect(counted).toBe(2);
    });
    await settle();
    expect(await plainBell()).toHaveTextContent(/^Notificações$/);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("reads the count each minute, only while the page is visible, and once more on return", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    open("/");
    await bell(2);
    expect(counted).toBe(1);
    unread = 3;
    await pass(MINUTE);
    await bell(3);
    expect(counted).toBe(2);

    setHidden(true);
    await pass(3 * MINUTE);
    expect(counted).toBe(2);
    setHidden(false);
    await pass(0);
    expect(counted).toBe(3);

    // Back again within the minute: the last read is recent enough.
    setHidden(true);
    setHidden(false);
    await pass(1000);
    expect(counted).toBe(3);
  });

  it("keeps the last count when a later read fails", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    open("/");
    await bell(2);
    refused = "/unread-count";
    await pass(MINUTE);
    expect(counted).toBe(2);
    await bell(2);
    refused = undefined;
    unread = 5;
    await pass(MINUTE);
    await bell(5);
  });

  it("asks nothing for a user who went away, so their session ends, and reads when they are back", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    open("/");
    await bell(2);
    await pass(10 * MINUTE);
    const before = counted;
    await pass(60 * MINUTE);
    expect(counted).toBe(before);
    fireEvent.pointerMove(document.body);
    await pass(0);
    expect(counted).toBe(before + 1);
  });
});

describe("the notification list", () => {
  it("lists what happened, to which run and when, and which are unread", async () => {
    list = [
      notification({}),
      notification({
        id: "n-2",
        kind: "run_failed",
        scope: "demand-daily",
        read_at: "2026-12-24T13:00:00Z",
      }),
    ];
    open("/notifications");
    const first = (await linkOf("demand-weekly")).closest("tr") as HTMLTableRowElement;
    expect(first).toHaveTextContent("24/12/2026");
    expect(first).toHaveTextContent(ptBR["notifications.unread"]);
    const failed = screen.getByRole("link", {
      name: `${ptBR["notifications.kind.run_failed"]}: demand-daily`,
    });
    expect(failed.closest("tr")).toHaveTextContent(ptBR["notifications.read"]);
    expect(await axeViolations()).toEqual([]);
  });

  it("opens the run of a notification and marks it read", async () => {
    const router = open("/notifications");
    await bell(2);
    fireEvent.click(await linkOf("demand-weekly"));
    await waitFor(() => {
      expect(router.state.location.pathname).toBe(`/forecast-runs/${RUN}`);
    });
    await bell(1);
    expect(sent).toEqual([{ path: "/notifications/n-1:read", body: undefined }]);
  });

  it("marks one read that opens in a new tab, and shows it", async () => {
    open("/notifications");
    const link = await linkOf("demand-weekly");
    fireEvent(link, new MouseEvent("auxclick", { bubbles: true, button: 2 })); // only its menu
    await settle();
    expect(sent).toEqual([]);
    fireEvent(link, new MouseEvent("auxclick", { bubbles: true, button: 1 }));
    await waitFor(() => {
      expect(link.closest("tr")).toHaveTextContent(ptBR["notifications.read"]);
    });
    await bell(1);
    fireEvent(link, new MouseEvent("auxclick", { bubbles: true, button: 1 }));
    await settle();
    expect(sent).toHaveLength(1); // it is read already
  });

  it("still opens the run when it cannot be marked read", async () => {
    refused = ":read";
    const router = open("/notifications");
    fireEvent.click(await linkOf("demand-weekly"));
    await waitFor(() => {
      expect(router.state.location.pathname).toBe(`/forecast-runs/${RUN}`);
    });
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    await settle();
    await bell(2);
  });

  it("loads more", async () => {
    list = Array.from({ length: 51 }, (_, at) =>
      notification({ id: `n-${String(at)}`, scope: `scope-${String(at)}` }),
    );
    open("/notifications");
    await linkOf("scope-49");
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.more"] }));
    expect(await linkOf("scope-50")).toBeInTheDocument();
  });

  it("says when there are none, and offers to try again when they cannot be read", async () => {
    list = [];
    open("/notifications");
    expect(await screen.findByText(ptBR["notifications.empty"])).toBeInTheDocument();

    cleanup();
    refused = "/notifications";
    open("/notifications");
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["notifications.error.generic"]);
    refused = undefined;
    list = [notification({})];
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.retry"] }));
    expect(await linkOf("demand-weekly")).toBeInTheDocument();
  });
});

describe("the notification preferences", () => {
  const openPreferences = async () => {
    open("/notifications");
    fireEvent.click(
      await screen.findByRole("link", { name: ptBR["notifications.preferences.title"] }),
    );
    await screen.findByRole("group", { name: ptBR["notifications.kind.run_failed"] });
  };

  it("saves each kind and channel on its own", async () => {
    await openPreferences();
    expect(await axeViolations()).toEqual([]);
    fireEvent.click(box("run_completed", "mail"));
    fireEvent.click(box("run_failed", "inApp"));
    save();
    expect(await screen.findByText(ptBR["notifications.preferences.saved"])).toBeInTheDocument();
    const chosen = [
      { kind: "run_completed", in_app: true, mail: false },
      { kind: "run_failed", in_app: false, mail: true },
    ];
    expect(sent).toEqual([{ path: "/me/notification-preferences", body: { preferences: chosen } }]);

    fireEvent.click(box("run_completed", "mail")); // changed again: no longer what was saved
    expect(screen.queryByText(ptBR["notifications.preferences.saved"])).not.toBeInTheDocument();

    cleanup();
    open("/notifications/preferences");
    await screen.findByRole("group", { name: ptBR["notifications.kind.run_failed"] });
    expect(box("run_completed", "mail")).not.toBeChecked();
    expect(box("run_completed", "inApp")).toBeChecked();
    expect(box("run_failed", "inApp")).not.toBeChecked();
    expect(box("run_failed", "mail")).toBeChecked();
  });

  it("keeps the choices when saving fails", async () => {
    await openPreferences();
    refused = "/notification-preferences";
    fireEvent.click(box("run_completed", "mail"));
    save();
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["notifications.error.generic"]);
    expect(box("run_completed", "mail")).not.toBeChecked();
    refused = undefined;
    save();
    expect(await screen.findByText(ptBR["notifications.preferences.saved"])).toBeInTheDocument();
    expect(preferences[0]).toEqual({ kind: "run_completed", in_app: true, mail: false });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    refused = "/notification-preferences"; // the same choices again: only the failure shows
    save();
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.queryByText(ptBR["notifications.preferences.saved"])).not.toBeInTheDocument();
  });
});

it.each(LOCALES)("shows both screens in each language: %s", async (locale) => {
  localStorage.setItem(LOCALE_STORAGE_KEY, locale);
  const words = catalogues[locale];
  open("/notifications");
  expect(
    await screen.findByRole("heading", { name: words["notifications.title"] }),
  ).toBeInTheDocument();
  await screen.findByRole("link", {
    name: `${words["notifications.kind.run_failed"]}: demand-daily`,
  });
  fireEvent.click(screen.getByRole("link", { name: words["notifications.preferences.title"] }));
  expect(
    await screen.findByRole("group", { name: words["notifications.kind.run_failed"] }),
  ).toBeInTheDocument();
});
