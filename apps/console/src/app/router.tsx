import {
  createRootRoute,
  createRoute,
  createRouter,
  Link,
  Outlet,
  redirect,
} from "@tanstack/react-router";
import { useIntl } from "react-intl";

import { LookPage } from "../features/support/LookPage";
import { TenantPage } from "../features/tenants/TenantPage";
import { TenantsPage } from "../features/tenants/TenantsPage";
import { Shell } from "./Shell";

const root = createRootRoute({
  component: () => (
    <Shell>
      <Outlet />
    </Shell>
  ),
  notFoundComponent: NotFound,
});

const home = createRoute({
  getParentRoute: () => root,
  path: "/",
  beforeLoad: () => {
    // eslint-disable-next-line @typescript-eslint/only-throw-error -- how the router is told to go elsewhere
    throw redirect({ to: "/tenants", replace: true });
  },
});

const tenants = createRoute({
  getParentRoute: () => root,
  path: "/tenants",
  /** The start of the slug looked for is in the address, so a reload and Back keep it. */
  validateSearch: (search: Record<string, unknown>): { slug?: string } =>
    typeof search.slug === "string" && search.slug !== "" ? { slug: search.slug } : {},
  component: function Tenants() {
    const { slug = "" } = tenants.useSearch();
    return <TenantsPage slug={slug} />;
  },
});

const tenant = createRoute({
  getParentRoute: () => root,
  path: "/tenants/$tenantId",
  component: function Tenant() {
    const { tenantId } = tenant.useParams();
    return <TenantPage key={tenantId} id={tenantId} />;
  },
});

const supportLook = createRoute({
  getParentRoute: () => root,
  path: "/tenants/$tenantId/support/$accessId",
  component: function SupportLook() {
    const { tenantId, accessId } = supportLook.useParams();
    return <LookPage key={accessId} tenantId={tenantId} accessId={accessId} />;
  },
});

function NotFound() {
  const intl = useIntl();
  return (
    <div className="flex flex-col items-start gap-3">
      <h1 className="text-2xl font-semibold">{intl.formatMessage({ id: "notFound.title" })}</h1>
      <Link to="/tenants" className="text-accent underline">
        {intl.formatMessage({ id: "notFound.back" })}
      </Link>
    </div>
  );
}

export function createConsoleRouter() {
  return createRouter({ routeTree: root.addChildren([home, tenants, tenant, supportLook]) });
}

declare module "@tanstack/react-router" {
  interface Register {
    router: ReturnType<typeof createConsoleRouter>;
  }
}
