import { CALLBACK_PATH, SIGNED_OUT_PATH } from "./session";

/**
 * The page the user is on, to come back to it. Read from the address bar only, never from a parameter, and always a
 * path of this app: `//host` would be another site's address.
 */
export function currentPage(): string {
  const { pathname, search, hash } = window.location;
  if (pathname === CALLBACK_PATH || pathname === SIGNED_OUT_PATH) return "/";
  return pathname.replace(/^\/+/, "/") + search + hash;
}
