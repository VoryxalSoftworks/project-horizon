import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import {
  ACME,
  FakeService,
  GLOBEX,
  INVITATION,
  openPortal,
  problem,
  ptBR,
} from "../../test/portal";

const accept = () => screen.findByRole("button", { name: "Aceitar o convite de Globex" });

/** A person whom one customer let in and another invites. */
function invited(): FakeService {
  const service = new FakeService();
  service.customers.push(INVITATION);
  return service;
}

describe("the customers of a supplier's person", () => {
  it("are those that let them in, with an end, and the invitations that wait, with a deadline", async () => {
    await openPortal("/", invited());

    expect(await screen.findByRole("link", { name: "Acme Foods" })).toHaveAttribute(
      "href",
      `/customers/${ACME}`,
    );
    expect(
      screen.getByText("Você lê pela empresa Synthetic Packaging. Acesso até 01/07/2027."),
    ).toBeInTheDocument();
    const card = screen.getByRole("region", { name: "Convite de Globex" });
    expect(card).toHaveTextContent("O convite vale até 20/01/2027.");
    expect(card).toHaveTextContent(ptBR["invitation.seen"]);
    expect(screen.queryByRole("link", { name: "Globex" })).toBeNull(); // nothing to read before
  });

  it("are none for an account that nobody let in", async () => {
    const service = new FakeService();
    service.customers = [];
    await openPortal("/", service);
    expect(await screen.findByText(ptBR["customers.none"])).toBeInTheDocument();
  });

  it("can be asked for again when the service did not answer", async () => {
    const service = new FakeService();
    service.instead = () => Promise.reject(new TypeError("fetch failed"));
    await openPortal("/", service);
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["error.unreachable"]);
    service.instead = () => undefined;
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.retry"] }));
    expect(await screen.findByRole("link", { name: "Acme Foods" })).toBeInTheDocument();
  });
});

describe("an invitation", () => {
  it("leads to what the customer sent once it is accepted, and the keyboard goes on from there", async () => {
    const { service } = await openPortal("/", invited());
    fireEvent.click(await accept());

    expect(await screen.findByRole("heading", { name: "Globex" })).toBeInTheDocument();
    expect(await screen.findByText("Embalagens por semana")).toBeInTheDocument();
    expect(window.location.pathname).toBe(`/customers/${GLOBEX}`);
    expect(screen.getByRole("main")).toHaveFocus();
    expect(service.asked).toContain(`POST /portal/v1/customers/${GLOBEX}:accept`);
  });

  it("shows nothing of the customer before, at its own address either", async () => {
    const { service } = await openPortal(`/customers/${GLOBEX}`, invited());
    const button = await accept();
    expect(service.asked).toEqual(["GET /portal/v1/customers"]); // no forecast is asked for
    button.focus();
    fireEvent.click(button);
    expect(await screen.findByText("Embalagens por semana")).toBeInTheDocument();
    expect(screen.getByRole("main")).toHaveFocus();
  });

  it("is sent once, and keeps the focus while it is", async () => {
    const { service } = await openPortal("/", invited());
    const button = await accept();
    let answer: (response: Response) => void = () => undefined;
    service.instead = () =>
      new Promise((resolve) => {
        answer = resolve;
      });
    button.focus();
    fireEvent.click(button);
    fireEvent.click(button);
    expect(button).toHaveFocus();
    expect(button).toHaveAttribute("aria-disabled", "true");
    await waitFor(() => {
      expect(service.asked.filter((one) => one.startsWith("POST"))).toHaveLength(1);
    });
    service.instead = () => undefined;
    answer(problem(404, "supplier_access_not_found"));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["error.supplier_access_not_found"],
    );
    expect(button).toHaveFocus();
  });
});

it("says that a customer sent nothing yet", async () => {
  const service = new FakeService();
  service.forecasts = [];
  await openPortal(`/customers/${ACME}`, service);
  expect(await screen.findByText(ptBR["forecasts.none"])).toBeInTheDocument();
});
