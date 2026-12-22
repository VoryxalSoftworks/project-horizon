import { createContext, use, useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";

import { AuthPage, type AuthPageKind } from "./AuthPage";
import { readMe, type Me, type MeAnswer, type Permission } from "./me";
import {
  CALLBACK_PATH,
  SIGNED_OUT_PATH,
  SignInError,
  session as appSession,
  type Session,
} from "./session";

export interface Account {
  me: Me;
  /** Undefined for the development identity, which has no session to end. */
  signOut: (() => void) | undefined;
}

type State = { kind: "starting" } | { kind: "signed-in"; me: Me } | { kind: AuthPageKind };

const AccountContext = createContext<Account | null>(null);

/** The page the user is on, to come back to it. Read from the address bar only, never from a parameter. */
function currentPage(): string {
  const { pathname, search, hash } = window.location;
  return pathname === CALLBACK_PATH || pathname === SIGNED_OUT_PATH
    ? "/"
    : pathname + search + hash;
}

/** The page to show for a sign-in that failed. */
function failed(error: unknown): State {
  return { kind: error instanceof SignInError ? error.reason : "unreachable" };
}

/** What `GET /v1/me` leads to, but for a 401. */
function opened(answer: Exclude<MeAnswer, { kind: "unauthenticated" }>): State {
  switch (answer.kind) {
    case "me":
      return { kind: "signed-in", me: answer.me };
    case "no_tenant":
      return { kind: "organization_not_set_up" };
    case "unreachable":
      return { kind: "unreachable" };
  }
}

/** Reads who is signed in. A first 401 lets the user choose an organization; a second one is final. */
async function openApp(session: Session, chosen: boolean): Promise<State> {
  const answer = await readMe(session);
  if (answer.kind !== "unauthenticated") return opened(answer);
  if (chosen) return { kind: "no_organization" };
  await session.signIn({ returnTo: currentPage(), chooseOrganization: true });
  return { kind: "starting" };
}

/** Into the app from any page but the callback: with the session that is open, or by a new sign-in. */
async function enter(session: Session, devServer: boolean): Promise<State> {
  if (session.signedIn) return openApp(session, false);
  if (devServer) {
    // HORIZON_DEV_TENANT: the local API answers a request without a token as that tenant.
    const answer = await readMe(session);
    if (answer.kind !== "unauthenticated") return opened(answer);
  }
  await session.signIn({ returnTo: currentPage() });
  return { kind: "starting" };
}

/** What a page load does. */
async function start(session: Session, devServer: boolean): Promise<State> {
  const { pathname } = window.location;
  if (pathname === SIGNED_OUT_PATH) return { kind: "signed-out" };
  if (pathname !== CALLBACK_PATH) return enter(session, devServer);
  const callback = new URL(window.location.href);
  window.history.replaceState(null, "", "/"); // the code leaves the address before anything else runs
  const { returnTo, chosen } = await session.complete(callback);
  window.history.replaceState(null, "", returnTo);
  return openApp(session, chosen);
}

export interface AuthProviderProps {
  children: ReactNode;
  session?: Session;
  /** Whether to try the API's development identity first; the production build never does. */
  devServer?: boolean;
}

/** Signs the user in before anything below it renders, and takes it away when the session ends. */
export function AuthProvider({
  children,
  session = appSession,
  devServer = import.meta.env.DEV,
}: AuthProviderProps) {
  const [state, setState] = useState<State>({ kind: "starting" });
  const started = useRef(false);

  const run = useCallback((step: Promise<State>) => {
    step.then(setState, (error: unknown) => {
      setState(failed(error));
    });
  }, []);

  useEffect(
    () =>
      session.onEnd((end) => {
        setState({ kind: end });
      }),
    [session],
  );

  useEffect(() => {
    if (started.current) return; // StrictMode runs effects twice, and a callback works once
    started.current = true;
    run(start(session, devServer));
  }, [run, session, devServer]);

  const signOut = useCallback(() => {
    session.signOut().catch((error: unknown) => {
      setState(failed(error));
    });
  }, [session]);

  const me = state.kind === "signed-in" ? state.me : undefined;
  const account = useMemo(
    () => (me === undefined ? null : { me, signOut: session.signedIn ? signOut : undefined }),
    [me, session, signOut],
  );

  if (account !== null) return <AccountContext value={account}>{children}</AccountContext>;
  return (
    <AuthPage
      kind={state.kind === "signed-in" ? "starting" : state.kind}
      onSignIn={() => {
        setState({ kind: "starting" });
        run(enter(session, devServer));
      }}
      onSignOut={signOut}
    />
  );
}

/** Who is signed in. */
export function useAccount(): Account {
  const account = use(AccountContext);
  if (account === null) throw new Error("useAccount needs an AuthProvider above it");
  return account;
}

/** Whether the user holds a permission. For what to show: the API enforces every permission on its own. */
export function useCan(): (permission: Permission) => boolean {
  const { me } = useAccount();
  return (permission) => me.permissions.includes(permission);
}
