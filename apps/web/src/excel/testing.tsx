/** For the tests of the pane: a workbook, an identity provider behind a dialog of Office, and an API that keeps the
 * edits of a plan and refuses as the backend does (`planning/http/edits.py`), cell by cell. */
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { fakeProvider, ISSUER, LOGOUT, type FakeProvider } from "@horizon/web-kit/testing";

import { callAs } from "../api/client";
import type { Me } from "../auth/me";
import { answer, plan, planApi, PLAN_ID, type GridQuery } from "../features/planning/fixtures";
import type { Edit, Preview } from "../features/planning/edits";
import { I18nProvider } from "../i18n/I18nProvider";
import { ptBR } from "../test/intl";
import { apiFor, meFixture } from "../test/me";
import { runDialog } from "./dialog";
import { Pane } from "./Pane";
import { DIALOG_PATH, paneSession, type PaneSession } from "./signIn";
import { emptyWorkbook, installStandIn, type StandInWorkbook } from "./standIn";

const ROOT = `/api/v1/plan-versions/${PLAN_ID}`;
export const planner = meFixture({ permissions: ["data.read", "consensus.edit"] });
export const config = () => Promise.resolve({ issuer: ISSUER });

export interface Sent {
  key: string | null;
  body: Record<string, unknown>;
}

/** The dialog of Office, whose pages run as the real ones do; Keycloak's answer at once. */
export function officeDialog(provider: FakeProvider) {
  const seen = {
    /** Every address that a page of the dialog had, Keycloak's too. */
    addresses: [] as string[],
    messages: [] as string[],
    open: false,
    /** What Keycloak does with the next request, in place of signing in. */
    instead: undefined as ((url: string) => string | undefined) | undefined,
    /** The person closes the dialog. */
    closeIt: (): void => undefined,
  };
  let toPane: (event: object) => void = () => undefined;
  let toChild: (event: object) => void = () => undefined;
  const { origin } = window.location;
  const show = (address: string) => {
    seen.addresses.push(address);
    const url = new URL(address);
    if (url.origin === origin && url.pathname === DIALOG_PATH) {
      void runDialog(url, show, config);
      return;
    }
    if (address.startsWith(LOGOUT)) return; // Keycloak asks there
    const instead = seen.instead;
    seen.instead = undefined;
    const next = instead === undefined ? provider.follow(address).href : instead(address);
    if (next !== undefined) show(next);
  };
  Object.assign(Office.context.ui, {
    displayDialogAsync: (url: string, _options: object, done: (result: object) => void) => {
      seen.open = true;
      let toEvents: (event: object) => void = () => undefined;
      seen.closeIt = () => {
        seen.open = false;
        toEvents({ error: 12006 });
      };
      done({
        status: "succeeded",
        value: {
          close: () => {
            seen.open = false;
          },
          messageChild: (message: string) => {
            seen.messages.push(message);
            toChild({ message, origin });
          },
          addEventHandler: (type: string, handler: (event: object) => void) => {
            if (type === "dialogMessageReceived") toPane = handler;
            else toEvents = handler;
          },
        },
      });
      show(url);
    },
    addHandlerAsync: (_type: string, handler: (event: object) => void, done: () => void) => {
      toChild = handler;
      done();
    },
    messageParent: (message: string) => {
      seen.messages.push(message);
      toPane({ message, origin });
    },
  });
  return seen;
}

/** A plan of two periods whose cells are changed one by one. */
export class PlanApi {
  me: Me = planner;
  made = plan;
  edits: Edit[] = []; // the oldest first
  sent: Sent[] = [];
  previews: Record<string, unknown>[] = [];
  /** The API applies an edit as it is made. */
  quick = true;
  /** The answer of the next edit is lost, after it was made. */
  lost = false;
  /** What a preview says besides. */
  says: Partial<Preview> = {};
  /** Refusals of the next requests, by the end of the path. */
  refusals: Record<string, (() => Response)[] | undefined> = {};

  #settled(): number {
    const waiting = this.edits.find(({ status }) => status === "pending");
    return waiting === undefined ? this.edits.length : waiting.seq - 1;
  }
  #of(code: string | null, period: string): Edit[] {
    return this.edits.filter(({ scope, first }) => scope[0]?.codes[0] === code && first === period);
  }
  #total(code: string | null, period: string, unchanged: number): number {
    return (
      this.#of(code, period).findLast(({ status }) => status === "applied")?.value ?? unchanged
    );
  }
  /** An edit of the number of "Bebidas" in the first week, unless `change` says otherwise. */
  add(change: Partial<Edit> = {}): Edit {
    const seq = this.edits.length + 1;
    const edit: Edit = {
      id: `01a2a8bc-0000-7000-8000-0000000001${String(seq).padStart(2, "0")}`,
      seq,
      base_seq: seq - 1,
      operation: "set_total",
      value: 1000,
      undoes: null,
      carried_from: null,
      rule: "proportional",
      reference_periods: null,
      basis: "consensus",
      scope: [{ hierarchy: "product", level: 3, codes: ["BEB"] }],
      first: "2027-01-04",
      last: "2027-01-04",
      demand_type: null,
      reason: "Campanha",
      created_by: "user-2",
      created_at: "2026-12-25T14:03:00Z",
      status: "applied",
      series: 10,
      delta: 0,
      error_code: null,
      ...change,
    };
    this.edits.push(edit);
    return edit;
  }

  readonly answer = async (request: Request): Promise<Response> => {
    const { pathname } = new URL(request.url);
    const path = pathname.slice(ROOT.length);
    if (!pathname.startsWith(ROOT) || request.method === "GET") {
      if (pathname === `${ROOT}/adjustments`)
        return Response.json({ items: [...this.edits].reverse(), next_cursor: null });
      return planApi(pathname, this.made) ?? apiFor(this.me)(request);
    }
    const body = (await request.clone().json()) as Record<string, unknown>;
    const refusal = this.refusals[path]?.shift();
    if (refusal !== undefined) return refusal();
    if (path === "/grid:query") {
      const found = answer(body as unknown as GridQuery);
      const rows = found.rows.map((row) => ({
        ...row,
        consensus: found.periods.map((period, at) =>
          this.#total(row.code, period, row.values[at] ?? 0),
        ),
      }));
      const seq = this.#settled();
      return Response.json({ ...found, rows, seq, pending: seq < this.edits.length });
    }
    if (this.made.status !== "draft") return refuse("plan_version_wrong_state");
    const { scope, first, value } = body as Pick<Edit, "scope" | "first" | "value">;
    const code = scope[0]?.codes[0] ?? null;
    const categories = answer({
      rows: [{ hierarchy: "product", level: 3 }],
      parents: [],
      filters: [],
      limit: 200,
    } satisfies GridQuery);
    const row = categories.rows.find((one) => one.code === code);
    const at = categories.periods.indexOf(first);
    const before = this.#total(code, first, row?.values[at] ?? 0);
    if (path === "/adjustments:preview") {
      this.previews.push(body);
      const preview: Preview = {
        seq: this.#settled(),
        before,
        after: value,
        statistical: 1500.4,
        locked: 0,
        basis: "consensus",
        series: 12,
        series_locked: 0,
        series_partly_locked: 0,
        series_changed: 10,
        series_at_zero: 2,
        series_from_zero: 0,
        series_to_zero: 0,
        bucket: "week",
        others: this.#of(code, first).reverse(),
        ...this.says,
      };
      return Response.json(preview);
    }
    const key = request.headers.get("Idempotency-Key");
    const again = this.sent.findIndex((one) => one.key === key);
    this.sent.push({ key, body });
    if (again >= 0) return Response.json({ ...this.edits.at(-1), unseen: [] }, { status: 202 });
    if (
      this.#of(code, first).some(
        ({ seq, status }) => seq > Number(body.base_seq) && status !== "failed",
      )
    )
      return refuse("adjustment_stale", { current: before, seq: this.#settled(), adjustments: [] });
    const edit = this.add({
      scope,
      first,
      value,
      reason: String(body.reason),
      created_by: this.me.user_id,
      status: this.quick ? "applied" : "pending",
    });
    if (this.lost) {
      this.lost = false;
      throw new TypeError("the answer was lost");
    }
    return Response.json({ ...edit, unseen: [] }, { status: 202 });
  };
}

export const refuse = (code: string, extra = {}, status = 409) =>
  Response.json({ code, ...extra }, { status });

export interface Scene {
  provider: FakeProvider;
  api: PlanApi;
  dialog: ReturnType<typeof officeDialog>;
  pane: PaneSession;
  book: StandInWorkbook;
}

/** The pane beside a workbook; nobody is signed in yet. */
export function openPane(book = emptyWorkbook(), api = new PlanApi()): Scene {
  installStandIn(book);
  const provider = fakeProvider();
  provider.api = api.answer;
  const dialog = officeDialog(provider);
  const pane = paneSession(config);
  callAs(pane.session);
  render(
    <I18nProvider>
      <Pane pane={pane} />
    </I18nProvider>,
  );
  return { provider, api, dialog, pane, book };
}

export const button = (name: string) => screen.findByRole("button", { name });
export async function press(name: string) {
  const found = await button(name);
  await waitFor(() => {
    if ((found as HTMLButtonElement).disabled) throw new Error(`"${name}" is off`);
  });
  fireEvent.click(found);
}
export const signIn = () => press(ptBR["auth.signIn"]);

export async function choose(label: string, value: string) {
  fireEvent.change(await screen.findByLabelText(label), { target: { value } });
}

/** Signs in and puts the plan's categories in a sheet. */
export async function readPlan({ book }: Scene) {
  await signIn();
  await choose(ptBR["excel.read.plan"], PLAN_ID);
  await press(ptBR["excel.read.do"]);
  await waitFor(() => {
    if (book.active === 0) throw new Error("no sheet was made");
  });
  await button(ptBR["excel.sheet.review"]);
}

/** What the open sheet shows, from the titles of the table down. */
export const shown = (book: StandInWorkbook) =>
  (book.sheets[book.active]?.cells ?? []).slice(2).map((line) => line.map(({ value }) => value));

/** Types in the row of a code, in the first period or another. */
export function typeIn(book: StandInWorkbook, code: string, value: string | number, period = 0) {
  const lines = book.sheets[book.active]?.cells ?? [];
  const row = lines.findIndex((line) => line[0]?.value === code);
  const cell = lines[row]?.[2 + period];
  if (cell === undefined) throw new Error(`no row ${code}`);
  cell.value = value;
}

export const line = async (row: string) => {
  const name = await screen.findByText(new RegExp(`^${row}, `), { selector: "li > p" });
  const item = name.closest("li");
  if (item === null) throw new Error("no line");
  return within(item);
};
export function giveReason(reason: string) {
  fireEvent.change(screen.getByLabelText(ptBR["excel.send.reason"]), { target: { value: reason } });
}
