/** What the end-to-end test needs to know about the environment it runs against. */
export interface Environment {
  /** The web app's address, which serves the API under /api. */
  url: string;
  /** Chromium host rules, for an object store whose links name a host the browser cannot resolve. */
  hostRules?: string;
  /** An installed browser to use, such as `msedge`, instead of Playwright's own Chromium. */
  channel?: string;
}

/** A user of a tenant of its own, who may load data and start forecast runs. */
export interface Account {
  user: string;
  password: string;
  /** In base32, as an authenticator app takes it. */
  otpSecret: string;
}

const optional = (name: string) => process.env[name] || undefined;

export function required(name: string): string {
  const value = optional(name);
  if (value === undefined) throw new Error(`${name} is not set (apps/web/README.md)`);
  return value;
}

export function environment(): Environment {
  return {
    url: optional("HORIZON_E2E_URL") ?? "http://127.0.0.1:5173",
    hostRules: optional("HORIZON_E2E_HOST_RULES"),
    channel: optional("HORIZON_E2E_CHANNEL"),
  };
}

export function account(): Account {
  return {
    user: required("HORIZON_E2E_USER"),
    password: required("HORIZON_E2E_PASSWORD"),
    otpSecret: required("HORIZON_E2E_OTP_SECRET"),
  };
}
