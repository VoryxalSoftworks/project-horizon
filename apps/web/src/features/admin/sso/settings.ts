/** What the screen's form holds, and what it sends of it. */
import type { Connection, ConnectionIn, Pair } from "./api";

export const PROVIDERS = ["entra", "google", "okta", "saml"] as const;
export type Provider = (typeof PROVIDERS)[number];
export const MAX_CERTIFICATES = 2;
export const MAX_PAIRS = 50;

const UUID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const OKTA_HOST = /^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.okta\.com$/;

export interface Draft {
  provider: Provider;
  directoryId: string;
  host: string;
  clientId: string;
  /** Typed here, sent once and never read back. */
  clientSecret: string;
  /** A day, or empty. */
  secretEndsOn: string;
  entityId: string;
  signInUrl: string;
  /** The certificates there are that stay, as the API gives them. */
  kept: readonly string[];
  /** New ones, in PEM. */
  added: string;
  emailAttribute: string;
  groupsAttribute: string;
  firstNameAttribute: string;
  lastNameAttribute: string;
  pairs: readonly Pair[];
}

export type Field = Exclude<keyof Draft, "kept">;
export type Flaw = "missing" | "invalid" | "tooMany";

export function isProvider(name: string): name is Provider {
  return (PROVIDERS as readonly string[]).includes(name);
}

export function draftOf(connection: Connection | null): Draft {
  const provider = connection?.provider ?? "entra";
  return {
    provider: isProvider(provider) ? provider : "entra",
    directoryId: connection?.directory_id ?? "",
    host: connection?.host ?? "",
    clientId: connection?.client_id ?? "",
    clientSecret: "",
    secretEndsOn: connection?.client_secret_ends_on ?? "",
    entityId: connection?.entity_id ?? "",
    signInUrl: connection?.sign_in_url ?? "",
    kept: connection?.certificates.map(({ certificate }) => certificate) ?? [],
    added: "",
    emailAttribute: connection?.email_attribute ?? "email",
    groupsAttribute: connection?.groups_attribute ?? "groups",
    firstNameAttribute: connection?.first_name_attribute ?? "firstName",
    lastNameAttribute: connection?.last_name_attribute ?? "lastName",
    pairs: connection?.groups ?? [],
  };
}

/** The certificates in a text: each PEM block, or all of it as one. */
export function certificatesIn(text: string): string[] {
  const blocks = text.match(/-----BEGIN CERTIFICATE-----[^-]+-----END CERTIFICATE-----/g);
  if (blocks !== null) return blocks;
  return text.trim() === "" ? [] : [text.trim()];
}

/** Whether the secret there is belongs to another application, or there is none. */
export function needsSecret(draft: Draft, now: Connection | null): boolean {
  if (draft.provider === "saml") return false;
  return (
    now?.provider !== draft.provider ||
    now.client_id !== draft.clientId.trim() ||
    (draft.provider === "entra" && now.directory_id !== draft.directoryId.trim().toLowerCase()) ||
    (draft.provider === "okta" && now.host !== draft.host.trim())
  );
}

/** What is missing or cannot be right, by field. The API checks the rest. */
export function flawsOf(draft: Draft, now: Connection | null): Partial<Record<Field, Flaw>> {
  const flaws: Partial<Record<Field, Flaw>> = {};
  const need = (field: "clientId" | "clientSecret" | "entityId") => {
    if (draft[field].trim() === "") flaws[field] = "missing";
  };
  const match = (field: "directoryId" | "host" | "signInUrl", form: RegExp) => {
    if (!form.test(draft[field].trim())) flaws[field] = "invalid";
  };
  if (draft.provider === "saml") {
    need("entityId");
    match("signInUrl", /^https:\/\/[^\s/]+\.[^\s/]+(\/\S*)?$/);
    const count = draft.kept.length + certificatesIn(draft.added).length;
    if (count === 0) flaws.added = "missing";
    if (count > MAX_CERTIFICATES) flaws.added = "tooMany";
    for (const field of [
      "emailAttribute",
      "groupsAttribute",
      "firstNameAttribute",
      "lastNameAttribute",
    ] as const)
      if (!/^\S+$/.test(draft[field].trim())) flaws[field] = "invalid";
  } else {
    need("clientId");
    if (needsSecret(draft, now)) need("clientSecret");
    if (draft.provider === "entra") match("directoryId", UUID);
    if (draft.provider === "okta") match("host", OKTA_HOST);
  }
  if (pairsOf(draft).some(({ group }) => group === "")) flaws.pairs = "missing";
  return flaws;
}

/** The pairs to send, each once: Google sends no groups. */
export function pairsOf({ provider, pairs }: Draft): Pair[] {
  if (provider === "google") return [];
  const found = new Map(
    pairs.map(({ group, role }) => [`${role} ${group.trim()}`, { group: group.trim(), role }]),
  );
  return [...found.values()];
}

/** Whether other pairs are sent than there are: that signs out everybody who came through the provider. */
export function pairsChange(draft: Draft, now: Connection | null): boolean {
  if (now === null) return false;
  const names = (pairs: readonly Pair[]) =>
    pairs
      .map(({ group, role }) => `${role} ${group}`)
      .sort()
      .join("\n");
  return names(pairsOf(draft)) !== names(now.groups);
}

export function connectionIn(draft: Draft, enabled: boolean): ConnectionIn {
  return { provider: providerIn(draft), groups: pairsOf(draft), enabled };
}

function providerIn(draft: Draft): ConnectionIn["provider"] {
  if (draft.provider === "saml")
    return {
      provider: "saml",
      entity_id: draft.entityId.trim(),
      sign_in_url: draft.signInUrl.trim(),
      certificates: [...draft.kept, ...certificatesIn(draft.added)],
      email_attribute: draft.emailAttribute.trim(),
      groups_attribute: draft.groupsAttribute.trim(),
      first_name_attribute: draft.firstNameAttribute.trim(),
      last_name_attribute: draft.lastNameAttribute.trim(),
    };
  const application = {
    client_id: draft.clientId.trim(),
    // Left out, the one there is stays.
    ...(draft.clientSecret === "" ? {} : { client_secret: draft.clientSecret }),
  };
  if (draft.provider === "google") return { provider: "google", ...application };
  const ends = { client_secret_ends_on: draft.secretEndsOn === "" ? null : draft.secretEndsOn };
  return draft.provider === "entra"
    ? {
        provider: "entra",
        directory_id: draft.directoryId.trim().toLowerCase(),
        ...application,
        ...ends,
      }
    : { provider: "okta", host: draft.host.trim(), ...application, ...ends };
}
