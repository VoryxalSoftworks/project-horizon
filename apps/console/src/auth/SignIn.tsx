/** Signs a platform admin in before any screen shows, and takes the screens away when the session ends. */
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
import { ApiError } from "@horizon/web-kit/lib";
import {
  CALLBACK_PATH,
  currentPage,
  SIGNED_OUT_PATH,
  SignInError,
  type Session,
} from "@horizon/web-kit/session";

import { consoleApi, type ConsoleApi } from "../api/client";
import { listPlans, type Plan } from "../features/tenants/api";
import { SignInPage, type SignInPageKind } from "./SignInPage";

export interface Console {
  api: ConsoleApi;
  /** The plans a tenant can be on, from the smallest to the largest. */
  plans: readonly Plan[];
  signOut: () => void;
}

type State = { kind: "open"; plans: Plan[] } | { kind: SignInPageKind };

const ConsoleContext = createContext<Console | null>(null);

/** The page for a sign-in, or a first call, that failed. */
function failed(error: unknown): State {
  if (error instanceof SignInError) return { kind: error.reason };
  if (error instanceof ApiError && error.code === "forbidden") return { kind: "no_access" };
  return { kind: "service_down" };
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

/** Opens the console: the first call is also what says whether this person is a platform admin. */
async function enter(session: Session, api: ConsoleApi): Promise<State> {
  if (!session.signedIn) {
    await session.signIn({ returnTo: currentPage() });
    return { kind: "starting" };
  }
  return { kind: "open", plans: await listPlans(api) };
}

async function start(session: Session, api: ConsoleApi): Promise<State> {
  const { pathname } = window.location;
  if (pathname === SIGNED_OUT_PATH) return { kind: "signed-out" };
  if (pathname === CALLBACK_PATH) await comeBack(session);
  return enter(session, api);
}

export function SignIn({ session, children }: { session: Session; children: ReactNode }) {
  const [state, setState] = useState<State>({ kind: "starting" });
  const started = useRef(false);
  const api = useMemo(() => consoleApi(session), [session]);

  const run = useCallback((step: Promise<State>) => {
    // A session that ended meanwhile, here or in another tab, has said so already: what was under way neither opens the
    // console without a token nor gives another reason.
    const settle = (next: State) => {
      setState((before) => (before.kind === "starting" ? next : before));
    };
    step.then(settle, (error: unknown) => {
      settle(failed(error));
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
    run(start(session, api));
  }, [run, session, api]);

  const again = useCallback(() => {
    setState({ kind: "starting" });
    run(enter(session, api));
  }, [run, session, api]);

  const signOut = useCallback(() => {
    session.signOut().catch((error: unknown) => {
      setState(failed(error));
    });
  }, [session]);

  // Back from Keycloak can restore the page as it was left, with nothing under way any more.
  const starting = state.kind === "starting";
  useLayoutEffect(() => {
    if (!starting) return;
    const restored = (event: PageTransitionEvent) => {
      if (event.persisted) run(enter(session, api));
    };
    window.addEventListener("pageshow", restored);
    return () => {
      window.removeEventListener("pageshow", restored);
    };
  }, [starting, run, session, api]);

  const plans = state.kind === "open" ? state.plans : undefined;
  const open = useMemo(
    () => (plans === undefined ? null : { api, plans, signOut }),
    [api, plans, signOut],
  );
  if (open !== null) return <ConsoleContext value={open}>{children}</ConsoleContext>;
  return (
    <SignInPage
      kind={state.kind === "open" ? "starting" : state.kind}
      onSignIn={again}
      onSignOut={signOut}
    />
  );
}

/** The service, the plans and the way out, for the screens. */
export function useConsole(): Console {
  const open = use(ConsoleContext);
  if (open === null) throw new Error("useConsole needs a SignIn above it");
  return open;
}
