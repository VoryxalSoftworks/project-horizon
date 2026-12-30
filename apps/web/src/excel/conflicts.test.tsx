/** What the grid does with an edit made meanwhile, from a sheet. */
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it } from "vitest";

import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { ptBR } from "../test/intl";
import {
  button,
  giveReason,
  line,
  openPane,
  press,
  readPlan,
  refuse,
  shown,
  typeIn,
  type Scene,
} from "./testing";

let scene: Scene;
beforeEach(async () => {
  sessionStorage.clear();
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  scene = openPane();
  await readPlan(scene);
});
afterEach(() => {
  cleanup();
  scene.pane.session.close();
});

const LIM = [{ hierarchy: "product" as const, level: 3, codes: ["LIM"] }];
const send = (count: number) =>
  press(count === 1 ? "Enviar 1 mudança" : `Enviar ${String(count)} mudanças`);

it("shows an edit made since the sheet was read, and asks before going over it", async () => {
  const { api, book } = scene;
  api.add({ value: 900, reason: "Ruptura" });
  typeIn(book, "BEB", 1200);
  typeIn(book, "LIM", 7);
  await press(ptBR["excel.sheet.review"]);
  const conflicted = await line("BEB");
  await conflicted.findByText(ptBR["excel.conflict"]);
  expect(
    conflicted.getByText(/Edição 1, .*outra pessoa: Total de 900\. Motivo: Ruptura/),
  ).toBeDefined();
  expect(conflicted.getByText("900")).toBeDefined(); // the number now

  // Without the tick, only the other one goes.
  giveReason("Campanha");
  await send(1);
  await waitFor(() => {
    expect(api.sent.map(({ body }) => body.scope)).toEqual([LIM]);
  });
  fireEvent.click(conflicted.getByLabelText(ptBR["excel.conflict.agree"]));
  await send(1);
  await screen.findByText(ptBR["excel.sheet.refreshed"]);
  expect(api.sent[1]?.body).toMatchObject({ value: 1200, base_seq: 1 });
  expect(
    shown(book)
      .map((one) => one[2])
      .slice(1, 3),
  ).toEqual([1200, 7]);
});

it("a conflict while sending stops that cell and not the others", async () => {
  const { api, book } = scene;
  typeIn(book, "BEB", 1200);
  typeIn(book, "LIM", 7);
  await press(ptBR["excel.sheet.review"]);
  await button("Enviar 2 mudanças");
  api.add({ value: 900 }); // after the check
  giveReason("Campanha");
  await send(2);

  const conflicted = await line("BEB");
  await conflicted.findByText(ptBR["excel.conflict"]);
  expect(conflicted.getByText("900")).toBeDefined();
  await (await line("LIM")).findByText(ptBR["excel.line.applied"]);
  expect(api.edits.map(({ value }) => value)).toEqual([900, 7]);
  await waitFor(async () => {
    expect(((await button("Enviar")) as HTMLButtonElement).disabled).toBe(true);
  });

  // It is sent over the number that was shown, as another decision.
  const [first] = api.sent.filter(({ body }) => body.value === 1200);
  fireEvent.click(conflicted.getByLabelText(ptBR["excel.conflict.agree"]));
  await send(1);
  await screen.findByText(ptBR["excel.sheet.refreshed"]);
  const again = api.sent.at(-1);
  expect(again?.body).toMatchObject({ value: 1200 });
  expect(again?.key).not.toBe(first?.key);
});

it("waits for an edit that is being applied", async () => {
  const { api, book } = scene;
  const earlier = api.add({ value: 900, status: "pending", series: null, delta: null });
  typeIn(book, "BEB", 1200);
  await press(ptBR["excel.sheet.review"]);
  const waiting = await line("BEB");
  await waiting.findByText(ptBR["planning.edit.waiting"]);
  expect(((await button("Enviar")) as HTMLButtonElement).disabled).toBe(true);

  earlier.status = "applied";
  await waiting.findByText(ptBR["excel.conflict"], undefined, { timeout: 4000 });
  expect(waiting.getByText("900")).toBeDefined();
});

it("follows what was sent until it was applied", async () => {
  const { api, book } = scene;
  api.quick = false;
  typeIn(book, "BEB", 1200);
  await press(ptBR["excel.sheet.review"]);
  await button("Enviar 1 mudança");
  giveReason("Campanha");
  await send(1);
  await (await line("BEB")).findByText(ptBR["planning.edits.pending"]);
  const [edit] = api.edits;
  if (edit !== undefined) edit.status = "applied";
  await screen.findByText(ptBR["excel.sheet.refreshed"], undefined, { timeout: 4000 });
});

it("an edit that was refused in the end leaves the cell as it was typed", async () => {
  const { api, book } = scene;
  api.quick = false;
  typeIn(book, "BEB", 1200);
  await press(ptBR["excel.sheet.review"]);
  await button("Enviar 1 mudança");
  giveReason("Campanha");
  await send(1);
  await waitFor(() => {
    expect(api.edits).toHaveLength(1);
  });
  Object.assign(api.edits[0] ?? {}, { status: "failed", error_code: "nothing_to_spread" });
  await (
    await line("BEB")
  ).findByText(ptBR["planning.error.nothing_to_spread"], undefined, {
    timeout: 4000,
  });
  expect(shown(book)[1]?.[2]).toBe(1200);
});

it("says the lowest total that the locks leave", async () => {
  const { api, book } = scene;
  api.refusals["/adjustments:preview"] = [() => refuse("locks_exceed_total", { locked: 1300 })];
  typeIn(book, "BEB", 1200);
  await press(ptBR["excel.sheet.review"]);
  const locked = await line("BEB");
  await locked.findByText(/1\.300/);
  expect(api.sent).toHaveLength(0);
});

it("sends a surprising total only after its warning was ticked", async () => {
  const { api, book } = scene;
  api.says = { basis: "equal", series_from_zero: 12 };
  typeIn(book, "BEB", 1200);
  await press(ptBR["excel.sheet.review"]);
  const tick = await screen.findByLabelText(ptBR["planning.warning.tick"]);
  expect(((await button("Enviar")) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(tick);
  await button("Enviar 1 mudança");
});

it("leaves nothing to take the sheet's place while cells are on their way", async () => {
  const { api, book } = scene;
  api.quick = false;
  typeIn(book, "BEB", 1200);
  await press(ptBR["excel.sheet.review"]);
  await button("Enviar 1 mudança");
  giveReason("Campanha");
  await send(1);
  await (await line("BEB")).findByText(ptBR["planning.edits.pending"]);
  const off = async (name: string) => ((await button(name)) as HTMLButtonElement).disabled;
  expect(await off(ptBR["excel.sheet.review"])).toBe(true);
  expect(await off(ptBR["excel.sheet.look"])).toBe(true);
  expect(await off(ptBR["excel.read.do"])).toBe(true);
  const [edit] = api.edits;
  if (edit !== undefined) edit.status = "applied";
  await screen.findByText(ptBR["excel.sheet.refreshed"], undefined, { timeout: 4000 });
  expect(await off(ptBR["excel.read.do"])).toBe(false);
});

it("checks a cell again, with no conflict, when another edit of it was still being applied", async () => {
  const { api, book } = scene;
  api.refusals["/adjustments"] = [() => refuse("adjustments_pending")];
  typeIn(book, "BEB", 1200);
  await press(ptBR["excel.sheet.review"]);
  await button("Enviar 1 mudança");
  giveReason("Campanha");
  await send(1);
  await waitFor(() => {
    expect(api.previews).toHaveLength(2);
  });
  await send(1);
  await screen.findByText(ptBR["excel.sheet.refreshed"]);
  expect(screen.queryByText(ptBR["excel.conflict"])).toBeNull();
  expect(api.edits.map(({ value }) => value)).toEqual([1200]);
});
