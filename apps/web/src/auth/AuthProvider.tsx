import {
  createContext,
  use,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type { ReactNode } from "react";
import {
  CALLBACK_PATH,
  currentPage,
  type Session,
  SIGNED_OUT_PATH,
  signInAt,
  SignInError,
} from "@horizon/web-kit/session";

import { AuthPage, type AuthPageKind } from "./AuthPage";
import { readMe, type Me, type MeAnswer, type Permission } from "./me";
import { session as appSession } from "./session";

export interface Account {
  me: Me;
  /** Reads who is signed in again, with a new token: the roles may have changed. Undefined when it can't be read now. */
  renew: () => Promise<Me | undefined>;
  /** Undefined for the development identity, which has no session to end. */
  signOut: (() => void) | undefined;
  /** Leaves the app to work in another organization, back at `returnTo`; undefined for a user of only one. */
  switchOrganization: ((returnTo: string) => void) | undefined;
}

type State = { kind: "starting" } | { kind: "signed-in"; me: Me } | { kind: AuthPageKind };

const AccountContext = createContext<Account | null>(null);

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

/** Into the app from any page but the callback: with the session that is open, or by a new sign-in. */
async function enter(session: Session, devServer: boolean): Promise<State> {
  // HORIZON_DEV_TENANT: the local API answers a request without a token as that tenant.
  if (session.signedIn || devServer) {
    const answer = await readMe(session);
    if (answer.kind !== "unauthenticated") return opened(answer);
  }
  const chosen = signInAt(window.location.pathname);
  await session.signIn(
    chosen === undefined ? { returnTo: currentPage() } : { returnTo: "/", ...chosen },
  );
  return { kind: "starting" };
}

/** What a page load does. */
async function start(session: Session, devServer: boolean): Promise<State> {
  const { pathname } = window.location;
  if (pathname === SIGNED_OUT_PATH) return { kind: "signed-out" };
  if (pathname !== CALLBACK_PATH) return enter(session, devServer);
  const callback = new URL(window.location.href);
  window.history.replaceState(null, "", "/"); // the code leaves the address before anything else runs
  try {
    const { returnTo, leaving } = await session.complete(callback);
    window.history.replaceState(null, "", returnTo);
    if (leaving) return { kind: "starting" };
    const answer = await readMe(session);
    // Keycloak was just asked for the user's organizations, so asking again would not help.
    return answer.kind === "unauthenticated" ? { kind: "no_organization" } : opened(answer);
  } catch (error) {
    // Trying again starts from the page asked for.
    if (error instanceof SignInError && error.returnTo !== undefined)
      window.history.replaceState(null, "", error.returnTo);
    throw error;
  }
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

  const switchOrganization = useCallback(
    (returnTo: string) => {
      setState({ kind: "starting" }); // the app and all it loaded go before the page does
      session.switchOrganization(returnTo).catch((error: unknown) => {
        window.history.replaceState(null, "", returnTo);
        setState(failed(error));
      });
    },
    [session],
  );

  const renew = useCallback(async () => {
    await session.renew();
    const answer = await readMe(session);
    if (answer.kind !== "me") return undefined;
    const { me: renewed } = answer;
    // Only while signed in: the session can end, or the user leave for another organization, meanwhile.
    setState((before) =>
      before.kind === "signed-in" ? { kind: "signed-in", me: renewed } : before,
    );
    return renewed;
  }, [session]);

  // Back from Keycloak can restore the page as it was left, with nothing under way any more. A layout effect, so
  // that no other page, such as "signed out", is ever on screen with this listener.
  const starting = state.kind === "starting";
  useLayoutEffect(() => {
    if (!starting) return;
    const restored = (event: PageTransitionEvent) => {
      if (event.persisted) run(enter(session, devServer));
    };
    window.addEventListener("pageshow", restored);
    return () => {
      window.removeEventListener("pageshow", restored);
    };
  }, [starting, run, session, devServer]);

  const me = state.kind === "signed-in" ? state.me : undefined;
  const account = useMemo(
    () =>
      me === undefined
        ? null
        : {
            me,
            renew,
            signOut: session.signedIn ? signOut : undefined,
            switchOrganization: session.severalOrganizations ? switchOrganization : undefined,
          },
    [me, renew, session, signOut, switchOrganization],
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
