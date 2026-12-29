/** What the end-to-end test runs against: by default the local stack, whose console it starts itself. */
export const APP = "http://127.0.0.1:5174";
export const SERVICE = "http://127.0.0.1:8002";

/** Set: the console is there already, at `APP`, as `kubectl port-forward` gives it (infra/scripts/preview-workflow.sh). */
export const DEPLOYED = Boolean(process.env.HORIZON_E2E_DEPLOYED);

/** The platform admins' realm, by a name: a browser takes no security key from a page at an IP address. */
export const ISSUER =
  process.env.HORIZON_PLATFORM_OIDC_ISSUER ?? "http://localhost:8080/realms/horizon-platform";

/** The short name of a synthetic tenant that is there already; the test changes its plan. */
export const TENANT = process.env.HORIZON_E2E_TENANT ?? "acme";

/** The short name of a tenant to ask for, where a provisioner runs that creates it. Without one the test asks for none. */
export const NEW_TENANT = process.env.HORIZON_E2E_NEW_TENANT;

/** An installed browser to use, such as `msedge`, instead of Playwright's own Chromium. */
export const CHANNEL = process.env.HORIZON_E2E_CHANNEL;
