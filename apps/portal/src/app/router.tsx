import { createRootRoute, createRoute, createRouter, Link, Outlet } from "@tanstack/react-router";
import { useIntl } from "react-intl";

import { CustomerPage } from "../features/customers/CustomerPage";
import { CustomersPage } from "../features/customers/CustomersPage";
import { ForecastPage } from "../features/forecasts/ForecastPage";
import { usePageTitle } from "../i18n/usePageTitle";
import { Shell } from "./Shell";

const root = createRootRoute({
  component: () => (
    <Shell>
      <Outlet />
    </Shell>
  ),
  notFoundComponent: NotFound,
});

const customers = createRoute({
  getParentRoute: () => root,
  path: "/",
  component: CustomersPage,
});

const customer = createRoute({
  getParentRoute: () => root,
  path: "/customers/$customerId",
  component: function Customer() {
    const { customerId } = customer.useParams();
    return <CustomerPage key={customerId} id={customerId} />;
  },
});

const forecast = createRoute({
  getParentRoute: () => root,
  path: "/customers/$customerId/forecasts/$forecastId",
  component: function Forecast() {
    const { customerId, forecastId } = forecast.useParams();
    return <ForecastPage key={forecastId} customerId={customerId} id={forecastId} />;
  },
});

function NotFound() {
  usePageTitle("notFound.title");
  const intl = useIntl();
  return (
    <div className="flex flex-col items-start gap-3">
      <h1 className="text-2xl font-semibold">{intl.formatMessage({ id: "notFound.title" })}</h1>
      <Link to="/" className="text-accent underline">
        {intl.formatMessage({ id: "customers.back" })}
      </Link>
    </div>
  );
}

export function createPortalRouter() {
  return createRouter({ routeTree: root.addChildren([customers, customer, forecast]) });
}

declare module "@tanstack/react-router" {
  interface Register {
    router: ReturnType<typeof createPortalRouter>;
  }
}
