import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { axeViolations } from "@horizon/web-kit/testing";

import { ptBR, withIntl } from "../../test/intl";
import type { SavedMapping } from "./api";
import { batch, channels, demand, saved, UPLOAD_ID } from "./fixtures";
import { MappingForm } from "./MappingForm";

const PERIOD = `${ptBR["data.column.period_start"]} (obrigatório)`;
const ITEM = `${ptBR["data.column.item_code"]} (obrigatório)`;
const STATE = `${ptBR["data.column.observation_state"]} (obrigatório)`;

function open(found?: SavedMapping, refusal?: string) {
  const sent: { path: string; body: unknown }[] = [];
  vi.stubGlobal("fetch", async (request: Request) => {
    const { pathname } = new URL(request.url);
    if (pathname === "/api/v1/datasets") return Response.json({ datasets: [demand, channels] });
    if (request.method === "GET")
      return found === undefined
        ? Response.json({ code: "mapping_not_found" }, { status: 404 })
        : Response.json(found);
    sent.push({ path: pathname.split("/").slice(5).join("/"), body: await request.json() });
    if (refusal !== undefined) return Response.json({ code: refusal }, { status: 422 });
    return request.method === "PUT"
      ? Response.json(saved)
      : Response.json({ ...batch, status: "staging" }, { status: 202 });
  });
  const onIngested = vi.fn();
  render(
    withIntl(
      <MappingForm
        uploadId={UPLOAD_ID}
        header={["SKU", "Semana", "Quantity"]}
        onIngested={onIngested}
      />,
    ),
  );
  return { sent, onIngested };
}

function pick(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}

async function pickDataset(name: string) {
  await screen.findByLabelText(ptBR["data.mapping.dataset"]);
  pick(ptBR["data.mapping.dataset"], name);
  await screen.findByRole("button", { name: ptBR["data.mapping.action"] });
}

const save = () => {
  fireEvent.click(screen.getByRole("button", { name: ptBR["data.mapping.action"] }));
};

describe("MappingForm", () => {
  it("suggests equal names, saves the mapping with its grain, then loads the file", async () => {
    const { sent, onIngested } = open();
    await pickDataset("demand_history");
    expect(screen.getByLabelText(ptBR["data.column.quantity"])).toHaveValue("column:Quantity");

    pick(PERIOD, "column:Semana");
    pick(ITEM, "column:SKU");
    pick(STATE, "constant");
    pick(`Valor fixo de ${ptBR["data.column.observation_state"]}`, "observed");
    pick(ptBR["data.mapping.dateFormat"], "%d/%m/%Y");
    pick(ptBR["data.mapping.decimal"], ",");
    pick(ptBR["data.mapping.bucket"], "week");
    expect(await axeViolations()).toEqual([]);
    save();

    await waitFor(() => {
      expect(onIngested).toHaveBeenCalled();
    });
    expect(sent).toEqual([
      {
        path: "mappings/demand_history",
        body: {
          columns: { period_start: "Semana", item_code: "SKU", quantity: "Quantity" },
          constants: { observation_state: "observed" },
          options: { date_format: "%d/%m/%Y", decimal_separator: "," },
          grain: { keys: ["item_code"], bucket: "week" },
        },
      },
      { path: "", body: { dataset: "demand_history", mapping_id: saved.id } },
    ]);
  });

  it("says what is missing and sends nothing", async () => {
    const { sent } = open();
    await pickDataset("demand_history");
    pick(STATE, "constant");
    save();

    expect(screen.getByLabelText(PERIOD)).toHaveAccessibleDescription(ptBR["data.mapping.missing"]);
    expect(screen.getByLabelText(ITEM)).toBeInvalid(); // the grain needs it, though the column is optional
    expect(
      screen.getByLabelText(`Valor fixo de ${ptBR["data.column.observation_state"]}`),
    ).toBeInvalid();
    expect(screen.getByLabelText(ptBR["data.mapping.bucket"])).toBeInvalid();
    expect(sent).toEqual([]);
    await waitFor(() => {
      expect(screen.getByLabelText(PERIOD)).toHaveFocus(); // the first one, which can be off the screen
    });
  });

  it("refuses a fixed value that is not written as the file writes them", async () => {
    const { sent } = open(saved);
    await pickDataset("demand_history");
    pick(ptBR["data.column.quantity"], "constant");
    const value = `Valor fixo de ${ptBR["data.column.quantity"]}`;
    pick(value, "10.5"); // the saved mapping has the decimal comma
    save();
    expect(screen.getByLabelText(value)).toHaveAccessibleDescription(
      ptBR["data.mapping.wrongValue"],
    );
    expect(sent).toEqual([]);
    pick(value, "10,5");
    expect(screen.getByLabelText(value)).toBeValid();
  });

  it("fills in the mapping saved for the same columns, with a format it does not offer itself", async () => {
    open(saved);
    await pickDataset("demand_history");

    expect(screen.getByText(ptBR["data.mapping.saved"])).toBeInTheDocument();
    expect(screen.getByLabelText(PERIOD)).toHaveValue("column:Semana"); // saved as "semana"
    expect(screen.getByLabelText(ITEM)).toHaveValue("column:SKU");
    expect(screen.getByLabelText(STATE)).toHaveValue("constant");
    expect(screen.getByLabelText(ptBR["data.mapping.dateFormat"])).toHaveValue("%b %Y");
    expect(screen.getByLabelText(ptBR["data.mapping.decimal"])).toHaveValue(",");
    expect(screen.getByLabelText(ptBR["data.mapping.bucket"])).toHaveValue("week");
  });

  it("asks for no period for master data, and shows the API's refusal", async () => {
    const { sent, onIngested } = open(undefined, "invalid_mapping");
    await pickDataset("channels");
    expect(screen.queryByLabelText(ptBR["data.mapping.bucket"])).not.toBeInTheDocument();
    pick(`${ptBR["data.column.channel_code"]} (obrigatório)`, "column:SKU");
    pick(`${ptBR["data.column.name"]} (obrigatório)`, "column:Semana");
    save();

    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["data.error.invalid_mapping"]);
    expect(sent[0]?.body).toMatchObject({ grain: null });
    expect(screen.getByRole("button", { name: ptBR["data.mapping.action"] })).toBeEnabled();
    expect(onIngested).toHaveBeenCalled(); // the batch may exist although the call failed: the page reads again
  });
});
