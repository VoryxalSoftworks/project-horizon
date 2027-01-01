import {
  Outlet,
  createRootRoute,
  createRoute,
  createRouter,
  useLocation,
  useMatches,
  useRouter,
  type AnyRoute,
  type RouterHistory,
} from "@tanstack/react-router";
import { createContext, use } from "react";
import { useIntl } from "react-intl";
import { useTheme } from "@horizon/web-kit/lib";

import { useAccount, useCan } from "../auth/AuthProvider";
import type { Permission } from "../auth/me";
import { ApiKeysPage } from "../features/admin/ApiKeysPage";
import { AuditPage } from "../features/admin/AuditPage";
import { filterOf } from "../features/admin/audit";
import { MembersPage } from "../features/admin/MembersPage";
import { SsoPage } from "../features/admin/sso/SsoPage";
import { SupportAccessPage } from "../features/admin/support/SupportAccessPage";
import { DataBrowserPage } from "../features/data/DataBrowserPage";
import { NewUploadPage } from "../features/data/NewUploadPage";
import { UploadPage } from "../features/data/UploadPage";
import { UploadsPage } from "../features/data/UploadsPage";
import { RunReviewPage } from "../features/forecasting/RunReviewPage";
import { NewRunPage } from "../features/forecasting/NewRunPage";
import { RunsPage } from "../features/forecasting/RunsPage";
import { InventoryHealthPage } from "../features/inventory/InventoryHealthPage";
import { NewSimulationPage } from "../features/inventory/NewSimulationPage";
import { purchaseViewOf } from "../features/inventory/purchases";
import { PurchasesPage } from "../features/inventory/PurchasesPage";
import { ReleasesPage } from "../features/inventory/ReleasesPage";
import { SimulationPage } from "../features/inventory/SimulationPage";
import { SimulationsPage } from "../features/inventory/SimulationsPage";
import { viewOf } from "../features/inventory/view";
import { NotificationsPage } from "../features/notifications/NotificationsPage";
import { PreferencesPage } from "../features/notifications/PreferencesPage";
import { useUnreadCount } from "../features/notifications/useUnreadCount";
import { PlanGridPage } from "../features/planning/PlanGridPage";
import { PlansPage } from "../features/planning/PlansPage";
import { searchOf } from "../features/planning/view";
import { CopyPage } from "../features/suppliers/CopyPage";
import { SendManyPage } from "../features/suppliers/SendManyPage";
import { SharePage } from "../features/suppliers/SharePage";
import { SupplierPage } from "../features/suppliers/SupplierPage";
import { SuppliersPage } from "../features/suppliers/SuppliersPage";
import type { MessageId } from "../i18n/locales";
import { AccessDenied } from "./AccessDenied";
import { AppShell, type NavItem } from "./AppShell";
import { HomePage } from "./HomePage";
import { useProfileLocale } from "./useProfileLocale";

/** Who may open a route: the holders of a permission, or everyone who is signed in. */
type OpenTo = Permission | "everyone";

declare module "@tanstack/react-router" {
  interface StaticDataRouteOption {
    /** Every route has it (guards.test.tsx). The app shows "no access" for a route without it. */
    openTo?: OpenTo;
  }
  interface HistoryState {
    /** When the forecast run that the address names was asked for. */
    startedAt?: number;
  }
}

/** The side navigation. A feature adds its route below and its entry here; an entry shows to those its route is open to. */
export const navigation: readonly { to: string; labelId: MessageId }[] = [
  { to: "/", labelId: "home.navLabel" },
  { to: "/data", labelId: "data.nav" },
  { to: "/forecast-runs", labelId: "review.navLabel" },
  { to: "/plans", labelId: "planning.title" },
  { to: "/inventory", labelId: "inventory.nav" },
  { to: "/purchases", labelId: "purchases.nav" },
  { to: "/suppliers", labelId: "suppliers.title" },
  { to: "/admin/members", labelId: "admin.nav" },
  { to: "/admin/sso", labelId: "admin.sso.nav" },
  { to: "/admin/api-keys", labelId: "admin.apiKeys.nav" },
  { to: "/admin/support-access", labelId: "admin.support.nav" },
  { to: "/admin/audit", labelId: "admin.audit.nav" },
];

/**
 * The screen of a route without the record it shows, which belongs to one organization: `/forecast-runs` for
 * `/forecast-runs/$runId`.
 */
function screenOf(fullPath: string): string {
  return fullPath.replace(/\/\$.*$/, "") || "/";
}

/** Reads the unread count of the header again. */
const RefreshUnread = createContext<() => void>(() => undefined);

function Root() {
  const { unread, refresh } = useUnreadCount();
  const { choice, setChoice } = useTheme();
  const { locale, changeLocale } = useProfileLocale();
  const intl = useIntl();
  const { me, signOut, switchOrganization } = useAccount();
  const can = useCan();
  const isOpen = (openTo: OpenTo | undefined) =>
    openTo !== undefined && (openTo === "everyone" || can(openTo));
  // Checked here, above the screen: one the user may not open never mounts, so it asks the API nothing.
  const openTo = useMatches({ select: (matches) => matches.at(-1)?.staticData.openTo });
  const screen = useMatches({
    select: (matches) =>
      screenOf((matches.at(-1) as { fullPath: string } | undefined)?.fullPath ?? "/"),
  });
  const routes: Record<string, AnyRoute | undefined> = useRouter().routesByPath;
  const items: NavItem[] = navigation
    .filter(({ to }) => isOpen(routes[to]?.options.staticData?.openTo))
    .map(({ to, labelId }) => ({ to, label: intl.formatMessage({ id: labelId }) }));
  return (
    <AppShell
      navigation={items}
      themeChoice={choice}
      onThemeChange={setChoice}
      locale={locale}
      onLocaleChange={changeLocale}
      userName={me.display_name}
      organization={me.tenant.name}
      unread={unread}
      onSignOut={signOut}
      onSwitchOrganization={
        switchOrganization &&
        (() => {
          switchOrganization(screen);
        })
      }
    >
      <RefreshUnread value={refresh}>
        {isOpen(openTo) ? <Outlet /> : <AccessDenied />}
      </RefreshUnread>
    </AppShell>
  );
}

const UUID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/;

/** The run that the address says was just started: the API may not have it yet. */
function startedIn(search: Record<string, unknown>): { started?: string } {
  const { started } = search;
  return typeof started === "string" && UUID.test(started) ? { started } : {};
}

const rootRoute = createRootRoute({ component: Root, staticData: { openTo: "everyone" } });

const homeRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/",
  staticData: { openTo: "everyone" },
  component: HomePage,
});

const runsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/forecast-runs",
  staticData: { openTo: "data.read" },
  validateSearch: startedIn,
  component: function RunsRoute() {
    return (
      <RunsPage
        {...startedIn(runsRoute.useSearch())} // the router keeps what the validation left out
        startedAt={useLocation({ select: ({ state }) => state.startedAt })}
        canStart={useCan()("forecast_runs.start")}
      />
    );
  },
});

const newRunRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/forecast-runs/new",
  staticData: { openTo: "forecast_runs.start" },
  component: function NewRunRoute() {
    const navigate = newRunRoute.useNavigate();
    return (
      <NewRunPage
        onStarted={(started) => {
          const state = { startedAt: Date.now() }; // kept when the page is loaded again
          void navigate({ to: "/forecast-runs", search: { started }, state });
        }}
      />
    );
  },
});

const runReviewRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/forecast-runs/$runId",
  staticData: { openTo: "data.read" },
  component: function RunReviewRoute() {
    const runId = runReviewRoute.useParams({ select: (params: { runId: string }) => params.runId });
    const can = useCan();
    return (
      <RunReviewPage
        runId={runId}
        canSimulate={can("inventory_policies.manage")}
        canCancel={can("forecast_runs.start")}
      />
    );
  },
});

const dataRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/data",
  staticData: { openTo: "data.read" },
  // An upload's page names the snapshot it made.
  validateSearch: (search: Record<string, unknown>): { snapshot?: string } =>
    typeof search.snapshot === "string" ? { snapshot: search.snapshot } : {},
  component: function DataRoute() {
    const snapshot = dataRoute.useSearch({
      select: (search: { snapshot?: string }) => search.snapshot,
    });
    return <DataBrowserPage snapshot={snapshot} />;
  },
});

const uploadsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/data/uploads",
  staticData: { openTo: "data.read" },
  component: function UploadsRoute() {
    return <UploadsPage canIngest={useCan()("data.ingest")} />;
  },
});

const newUploadRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/data/uploads/new",
  staticData: { openTo: "data.ingest" },
  component: function NewUploadRoute() {
    const navigate = newUploadRoute.useNavigate();
    return (
      <NewUploadPage
        onSent={(uploadId) => {
          void navigate({ to: "/data/uploads/$uploadId", params: { uploadId } });
        }}
      />
    );
  },
});

const uploadRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/data/uploads/$uploadId",
  staticData: { openTo: "data.read" },
  component: function UploadRoute() {
    const uploadId = uploadRoute.useParams({
      select: (params: { uploadId: string }) => params.uploadId,
    });
    return <UploadPage key={uploadId} uploadId={uploadId} canIngest={useCan()("data.ingest")} />;
  },
});

const plansRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/plans",
  staticData: { openTo: "data.read" },
  component: function PlansRoute() {
    const navigate = plansRoute.useNavigate();
    return (
      <PlansPage
        canCreate={useCan()("consensus.edit")}
        onMade={(plan) => {
          void navigate({ to: "/plans/$planId", params: { planId: plan.id } });
        }}
      />
    );
  },
});

const planGridRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/plans/$planId",
  staticData: { openTo: "data.read" },
  validateSearch: searchOf, // the view is in the address, to reload and to share
  component: function PlanGridRoute() {
    const planId = planGridRoute.useParams({
      select: (params: { planId: string }) => params.planId,
    });
    const navigate = planGridRoute.useNavigate();
    return (
      <PlanGridPage
        planId={planId}
        search={searchOf(planGridRoute.useSearch())} // the router keeps what the validation left out
        onSearch={(search, replace) => {
          void navigate({ search, replace, resetScroll: false });
        }}
        onOpen={(id) => {
          void navigate({ to: "/plans/$planId", params: { planId: id }, search: {} });
        }}
      />
    );
  },
});

const inventoryRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/inventory",
  staticData: { openTo: "data.read" },
  validateSearch: viewOf, // the view is in the address, to reload and to share
  component: function InventoryRoute() {
    const navigate = inventoryRoute.useNavigate();
    return (
      <InventoryHealthPage
        view={viewOf(inventoryRoute.useSearch())} // the router keeps what the validation left out
        onView={(search) => {
          void navigate({ search });
        }}
      />
    );
  },
});

const simulationsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/inventory/simulations",
  staticData: { openTo: "data.read" },
  component: function SimulationsRoute() {
    return <SimulationsPage canAsk={useCan()("inventory_policies.manage")} />;
  },
});

/** What the form of a simulation starts from: a run, or an earlier simulation. */
function simulationStart(search: Record<string, unknown>): { run?: string; from?: string } {
  const { run, from } = search;
  return {
    ...(typeof run === "string" && UUID.test(run) && { run }),
    ...(typeof from === "string" && UUID.test(from) && { from }),
  };
}

const newSimulationRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/inventory/simulations/new",
  staticData: { openTo: "inventory_policies.manage" },
  validateSearch: simulationStart,
  component: function NewSimulationRoute() {
    const navigate = newSimulationRoute.useNavigate();
    return (
      <NewSimulationPage
        {...simulationStart(newSimulationRoute.useSearch())} // the router keeps what the validation left out
        onAsked={(simulationId) => {
          void navigate({ to: "/inventory/simulations/$simulationId", params: { simulationId } });
        }}
      />
    );
  },
});

const simulationRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/inventory/simulations/$simulationId",
  staticData: { openTo: "data.read" },
  component: function SimulationRoute() {
    const simulationId = simulationRoute.useParams({
      select: (params: { simulationId: string }) => params.simulationId,
    });
    return (
      <SimulationPage
        key={simulationId}
        simulationId={simulationId}
        canAsk={useCan()("inventory_policies.manage")}
      />
    );
  },
});

const purchasesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/purchases",
  staticData: { openTo: "data.read" },
  validateSearch: purchaseViewOf, // the view is in the address, to reload and to share
  component: function PurchasesRoute() {
    const navigate = purchasesRoute.useNavigate();
    return (
      <PurchasesPage
        view={purchaseViewOf(purchasesRoute.useSearch())} // the router keeps what the validation left out
        canManage={useCan()("recommendations.manage")}
        onView={(search) => {
          void navigate({ search });
        }}
      />
    );
  },
});

const purchaseReleasesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/purchases/releases",
  staticData: { openTo: "data.read" },
  component: ReleasesPage,
});

const suppliersRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/suppliers",
  staticData: { openTo: "data.read" },
  component: function SuppliersRoute() {
    const navigate = suppliersRoute.useNavigate();
    const can = useCan();
    return (
      <SuppliersPage
        canLetIn={can("suppliers.manage")}
        canShare={can("supplier_shares.manage")}
        onMade={(supplierId) => {
          void navigate({ to: "/suppliers/$supplierId", params: { supplierId } });
        }}
      />
    );
  },
});

const sendManyRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/suppliers/send",
  staticData: { openTo: "supplier_shares.manage" },
  component: SendManyPage,
});

const supplierRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/suppliers/$supplierId",
  staticData: { openTo: "data.read" },
  component: function SupplierRoute() {
    const navigate = supplierRoute.useNavigate();
    const supplierId = supplierRoute.useParams({
      select: (params: { supplierId: string }) => params.supplierId,
    });
    const can = useCan();
    return (
      <SupplierPage
        key={supplierId}
        supplierId={supplierId}
        canLetIn={can("suppliers.manage")}
        canShare={can("supplier_shares.manage")}
        canReadMembers={can("users.manage")}
        onPrepared={(copyId) => {
          void navigate({
            to: "/suppliers/$supplierId/forecasts/$copyId",
            params: { supplierId, copyId },
          });
        }}
      />
    );
  },
});

const newShareRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/suppliers/$supplierId/shares/new",
  staticData: { openTo: "supplier_shares.manage" },
  component: function NewShareRoute() {
    const navigate = newShareRoute.useNavigate();
    const supplierId = newShareRoute.useParams({
      select: (params: { supplierId: string }) => params.supplierId,
    });
    return (
      <SharePage
        supplierId={supplierId}
        onSaved={() => {
          void navigate({ to: "/suppliers/$supplierId", params: { supplierId } });
        }}
      />
    );
  },
});

const shareRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/suppliers/$supplierId/shares/$shareId",
  staticData: { openTo: "supplier_shares.manage" },
  component: function ShareRoute() {
    const navigate = shareRoute.useNavigate();
    const { supplierId, shareId } = shareRoute.useParams({
      select: (params: { supplierId: string; shareId: string }) => params,
    });
    return (
      <SharePage
        supplierId={supplierId}
        shareId={shareId}
        onSaved={() => {
          void navigate({ to: "/suppliers/$supplierId", params: { supplierId } });
        }}
      />
    );
  },
});

const copyRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/suppliers/$supplierId/forecasts/$copyId",
  staticData: { openTo: "data.read" },
  component: function CopyRoute() {
    const navigate = copyRoute.useNavigate();
    const { supplierId, copyId } = copyRoute.useParams({
      select: (params: { supplierId: string; copyId: string }) => params,
    });
    const can = useCan();
    return (
      <CopyPage
        key={copyId}
        supplierId={supplierId}
        copyId={copyId}
        canShare={can("supplier_shares.manage")}
        canReadMembers={can("users.manage")}
        onPrepared={(next) => {
          void navigate({
            to: "/suppliers/$supplierId/forecasts/$copyId",
            params: { supplierId, copyId: next },
          });
        }}
      />
    );
  },
});

const membersRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/admin/members",
  staticData: { openTo: "users.manage" },
  component: MembersPage,
});

const ssoRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/admin/sso",
  staticData: { openTo: "sso.manage" },
  component: SsoPage,
});

const apiKeysRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/admin/api-keys",
  staticData: { openTo: "api_keys.manage" },
  component: function ApiKeysRoute() {
    return <ApiKeysPage canReadMembers={useCan()("users.manage")} />;
  },
});

const supportAccessRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/admin/support-access",
  staticData: { openTo: "support_access.manage" },
  component: function SupportAccessRoute() {
    return <SupportAccessPage canReadMembers={useCan()("users.manage")} />;
  },
});

const auditRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/admin/audit",
  staticData: { openTo: "audit.read" },
  validateSearch: filterOf, // the filters are in the address, to reload and to share
  component: function AuditRoute() {
    const navigate = auditRoute.useNavigate();
    return (
      <AuditPage
        filter={filterOf(auditRoute.useSearch())} // the router keeps what the validation left out
        canReadMembers={useCan()("users.manage")}
        onFilter={(search) => {
          void navigate({ search });
        }}
      />
    );
  },
});

const notificationsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/notifications",
  staticData: { openTo: "everyone" },
  component: function NotificationsRoute() {
    return <NotificationsPage onRead={use(RefreshUnread)} />;
  },
});

const notificationPreferencesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/notifications/preferences",
  staticData: { openTo: "everyone" },
  component: function PreferencesRoute() {
    return (
      <PreferencesPage
        managesSso={useCan()("sso.manage")}
        managesPurchases={useCan()("recommendations.manage")}
      />
    );
  },
});

const routeTree = rootRoute.addChildren([
  homeRoute,
  dataRoute,
  uploadsRoute,
  newUploadRoute,
  uploadRoute,
  runsRoute,
  newRunRoute,
  runReviewRoute,
  plansRoute,
  planGridRoute,
  inventoryRoute,
  simulationsRoute,
  newSimulationRoute,
  simulationRoute,
  purchasesRoute,
  purchaseReleasesRoute,
  suppliersRoute,
  sendManyRoute,
  supplierRoute,
  newShareRoute,
  shareRoute,
  copyRoute,
  membersRoute,
  ssoRoute,
  apiKeysRoute,
  supportAccessRoute,
  auditRoute,
  notificationsRoute,
  notificationPreferencesRoute,
]);

/** The app's router; tests pass a memory history. */
export function createAppRouter(history?: RouterHistory) {
  return createRouter({ routeTree, ...(history === undefined ? {} : { history }) });
}
