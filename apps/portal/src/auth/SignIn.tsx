/** Signs a supplier's person in before any page shows, and takes the pages away when the session ends. */
import {
  createContext,
  use,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import {
  CALLBACK_PATH,
  currentPage,
  SIGNED_OUT_PATH,
  SignInError,
  type Session,
} from "@horizon/web-kit/session";

import { portalApi, type PortalApi } from "../api/client";
import { SignInPage, type SignInPageKind } from "./SignInPage";

export interface Portal {
  api: PortalApi;
  signOut: () => void;
}

type State = "open" | SignInPageKind;

const PortalContext = createContext<Portal | null>(null);

/** The page for a sign-in that failed. */
function failed(error: unknown): State {
  return error instanceof SignInError ? error.reason : "unreachable";
}

/** Finishes the sign-in that comes back from Keycloak. The code leaves the address before anything else runs. */
async function comeBack(session: Session): Promise<void> {
  const callback = new URL(window.location.href);
  window.history.replaceState(null, "", "/");
  try {
    const { returnTo } = await session.complete(callback);
    window.history.replaceState(null, "", returnTo);
  } catch (error) {
    // Trying again starts from the page asked for.
    if (error instanceof SignInError && error.returnTo !== undefined)
      window.history.replaceState(null, "", error.returnTo);
    throw error;
  }
}

/** Opens the portal. What a person may see is the service's to say: an account that nobody let in sees no customer. */
async function enter(session: Session): Promise<State> {
  if (session.signedIn) return "open";
  await session.signIn({ returnTo: currentPage() });
  return "starting";
}

async function start(session: Session): Promise<State> {
  const { pathname } = window.location;
  if (pathname === SIGNED_OUT_PATH) return "signed-out";
  if (pathname === CALLBACK_PATH) await comeBack(session);
  return enter(session);
}

export function SignIn({ session, children }: { session: Session; children: ReactNode }) {
  const [state, setState] = useState<State>("starting");
  const started = useRef(false);

  const run = useCallback((step: Promise<State>) => {
    // A session that ended meanwhile, here or in another tab, has said so already: what was under way neither opens the
    // portal without a token nor gives another reason.
    const settle = (next: State) => {
      setState((before) => (before === "starting" ? next : before));
    };
    step.then(settle, (error: unknown) => {
      settle(failed(error));
    });
  }, []);

  useEffect(() => session.onEnd(setState), [session]);

  useEffect(() => {
    if (started.current) return; // StrictMode runs effects twice, and a callback works once
    started.current = true;
    run(start(session));
  }, [run, session]);

  const again = useCallback(() => {
    setState("starting");
    run(enter(session));
  }, [run, session]);

  // Back from Keycloak can restore the page as it was left, with nothing under way any more.
  const starting = state === "starting";
  useLayoutEffect(() => {
    if (!starting) return;
    const restored = (event: PageTransitionEvent) => {
      if (event.persisted) run(enter(session));
    };
    window.addEventListener("pageshow", restored);
    return () => {
      window.removeEventListener("pageshow", restored);
    };
  }, [starting, run, session]);

  const portal = useMemo(
    () => ({
      api: portalApi(session),
      signOut: () => {
        session.signOut().catch((error: unknown) => {
          setState(failed(error));
        });
      },
    }),
    [session],
  );
  if (state === "open") return <PortalContext value={portal}>{children}</PortalContext>;
  return <SignInPage kind={state} onSignIn={again} />;
}

/** The service and the way out, for the pages. */
export function usePortal(): Portal {
  const portal = use(PortalContext);
  if (portal === null) throw new Error("usePortal needs a SignIn above it");
  return portal;
}
