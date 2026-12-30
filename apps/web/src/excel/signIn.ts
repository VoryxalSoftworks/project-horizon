/** The sign-in of the pane (10-frontend §2.1). Excel shows the pane inside a page of its own, where Keycloak refuses to
 * be, so the sign-in runs in a dialog of Office (dialog.ts). The pane makes the PKCE verifier and keeps it; the dialog
 * only brings back the code, which is of no use without it. The tokens are never anywhere but in the pane's memory. */
import { loadConfig, Session, SignInError, type SignInConfig } from "@horizon/web-kit/session";

/** The page of the dialog, which is also where Keycloak sends the user back to. */
export const DIALOG_PATH = "/excel/dialog.html";

/** Someone closed the dialog. */
const CLOSED = 12006;

export interface PaneSession {
  session: Session;
  /** Resolves once somebody is signed in. `company`: the alias of the organization whose own provider signs them in;
   * without one, Keycloak asks for a password. */
  signIn: (company?: string) => Promise<void>;
  /** Forgets the tokens and opens Keycloak's page that ends its session. */
  signOut: () => Promise<void>;
}

export function paneSession(config: () => Promise<SignInConfig> = loadConfig): PaneSession {
  let dialog: Office.Dialog | undefined;
  let waiting: { resolve: () => void; reject: (error: unknown) => void } | undefined;

  const close = () => {
    dialog?.close();
    dialog = undefined;
  };
  const end = (error?: unknown) => {
    close();
    const waited = waiting;
    waiting = undefined;
    if (error === undefined) waited?.resolve();
    else waited?.reject(error);
  };

  /** The dialog says how Keycloak answered. A sign-in can go on to another page of it, to choose an organization. */
  const answered = (message: string) => {
    let search: unknown;
    try {
      search = (JSON.parse(message) as { search?: unknown }).search;
    } catch {
      return;
    }
    if (waiting === undefined || typeof search !== "string") return;
    session.complete(new URL(DIALOG_PATH + search, window.location.origin)).then(({ leaving }) => {
      if (!leaving) end();
    }, end);
  };

  const show = (url: string) => {
    // An Office that cannot tell the dialog anything opens another one: there is one at a time.
    if (!Office.context.requirements.isSetSupported("DialogApi", "1.2")) close();
    if (dialog !== undefined) {
      dialog.messageChild(JSON.stringify({ to: url }), { targetOrigin: window.location.origin });
      return;
    }
    const first = new URL(DIALOG_PATH, window.location.origin);
    first.searchParams.set("to", url);
    Office.context.ui.displayDialogAsync(first.href, { height: 70, width: 35 }, (opened) => {
      if (opened.status !== Office.AsyncResultStatus.Succeeded) {
        end(new SignInError("refused"));
        return;
      }
      const mine = opened.value;
      dialog = mine;
      mine.addEventHandler(Office.EventType.DialogMessageReceived, (event) => {
        if (dialog !== mine || !("message" in event)) return;
        // Older versions do not say where a message is from, and take none from another origin.
        if (event.origin !== undefined && event.origin !== window.location.origin) return;
        answered(event.message);
      });
      mine.addEventHandler(Office.EventType.DialogEventReceived, (event) => {
        if (dialog !== mine) return;
        dialog = undefined; // Office closed it, or cannot show its page
        end(
          new SignInError("error" in event && event.error !== CLOSED ? "unreachable" : "refused"),
        );
      });
    });
  };

  const session = new Session({
    config,
    callbackPath: DIALOG_PATH,
    open: show,
    // The ID token stays here: without it, Keycloak asks the user to confirm.
    post: (url, fields) => {
      const query = new URLSearchParams(fields);
      query.delete("id_token_hint");
      close();
      show(`${url}?${query.toString()}`);
    },
  });

  return {
    session,
    signIn: (company) => {
      end(new SignInError("refused")); // one at a time
      return new Promise<void>((resolve, reject) => {
        waiting = { resolve, reject };
        session.signIn({ returnTo: "/", provider: company ?? null }).catch(end);
      });
    },
    signOut: () => session.signOut(),
  };
}
