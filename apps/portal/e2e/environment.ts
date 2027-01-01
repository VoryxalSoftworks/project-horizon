/** What the end-to-end test runs against: the local stack, whose portal it starts itself. */
export const APP = "http://127.0.0.1:5175";
export const SERVICE = "http://127.0.0.1:8003";

/** The realm of the suppliers' people. */
export const ISSUER =
  process.env.HORIZON_SUPPLIER_OIDC_ISSUER ?? "http://127.0.0.1:8080/realms/horizon-suppliers";

/** An installed browser to use, such as `msedge`, instead of Playwright's own Chromium. */
export const CHANNEL = process.env.HORIZON_E2E_CHANNEL;
