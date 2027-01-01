import { fireEvent, screen } from "@testing-library/react";
import { axeViolations } from "@horizon/web-kit/testing";
import { expect, it } from "vitest";

import { catalogues, LOCALES, type MessageId } from "../i18n/locales";
import { ACME, FakeService, GLOBEX, INVITATION, openPortal, ptBR, WEEKLY } from "../test/portal";
import { createPortalRouter } from "./router";

const NOBODY = "9a1b2c3d-0000-4000-8000-00000000dead";

/** Each route of the app, as a person finds it: what it opens, and what it shows once it is there. */
const PAGES: [route: string, path: string, shows: string, title: MessageId][] = [
  ["/", "/", "Acme Foods", "customers.title"],
  ["/customers/$customerId", `/customers/${ACME}`, "Embalagens por semana", "forecasts.title"],
  [
    "/customers/$customerId",
    `/customers/${GLOBEX}`,
    "Aceitar o convite de Globex",
    "forecasts.title",
  ],
  [
    "/customers/$customerId",
    `/customers/${NOBODY}`,
    ptBR["error.supplier_access_not_found"],
    "forecasts.title",
  ],
  [
    "/customers/$customerId/forecasts/$forecastId",
    `/customers/${ACME}/forecasts/${WEEKLY}`,
    "ITEM-200",
    "forecast.title",
  ],
  [
    "/customers/$customerId/forecasts/$forecastId",
    `/customers/${ACME}/forecasts/${NOBODY}`,
    ptBR["error.supplier_copy_not_found"],
    "forecast.title",
  ],
  ["__root__", "/nowhere", ptBR["notFound.title"], "notFound.title"],
];

it.each(PAGES)(
  "%s at %s says what the numbers are, has a title without names, and axe finds nothing",
  async (_, path, shows, title) => {
    const service = new FakeService();
    service.customers.push(INVITATION);
    await openPortal(path, service);
    expect(await screen.findByText(shows)).toBeInTheDocument();
    expect(screen.getByText(ptBR.notAnOrder)).toBeInTheDocument();
    expect(document.title).toBe(`${ptBR[title]} · Horizon`);
    expect(await axeViolations()).toEqual([]);
  },
);

it("knows every route: one added later has to be in the list above", () => {
  const routes = Object.keys(createPortalRouter().routesById);
  expect(routes.sort()).toEqual([...new Set(PAGES.map(([route]) => route))].sort());
});

it("speaks the three languages of the invitations, and keeps the choice", async () => {
  await openPortal("/");
  const said = (locale: (typeof LOCALES)[number], id: MessageId) => catalogues[locale][id];
  const language = await screen.findByRole("combobox");
  for (const locale of LOCALES) {
    fireEvent.change(language, { target: { value: locale } });
    expect(await screen.findByText(said(locale, "notAnOrder"))).toBeInTheDocument();
    expect(document.documentElement.lang).toBe(locale);
    expect(localStorage.getItem("horizon.locale")).toBe(locale);
  }
});

it("calls no link to another page the current one", async () => {
  await openPortal(`/customers/${ACME}/forecasts/${WEEKLY}`);
  await screen.findByRole("table");
  for (const link of screen.getAllByRole("link")) expect(link).not.toHaveAttribute("aria-current");
});
