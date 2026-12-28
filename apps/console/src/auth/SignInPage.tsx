import { useIntl } from "react-intl";
import { Button, Card } from "@horizon/web-kit/design-system";
import type { SessionEnd, SignInFailure } from "@horizon/web-kit/session";

import type { MessageId } from "../i18n/locales";

export type SignInPageKind = "starting" | SignInFailure | SessionEnd | "no_access" | "service_down";

interface Page {
  title: MessageId;
  body: MessageId;
  action: "auth.signIn" | "auth.tryAgain" | "auth.signOut";
}

const pages: Record<Exclude<SignInPageKind, "starting">, Page> = {
  "signed-out": {
    title: "auth.signedOut.title",
    body: "auth.signedOut.body",
    action: "auth.signIn",
  },
  expired: { title: "auth.expired.title", body: "auth.expired.body", action: "auth.signIn" },
  refused: { title: "auth.refused.title", body: "auth.refused.body", action: "auth.tryAgain" },
  unreachable: {
    title: "auth.unreachable.title",
    body: "auth.unreachable.body",
    action: "auth.tryAgain",
  },
  not_configured: {
    title: "auth.notConfigured.title",
    body: "auth.notConfigured.body",
    action: "auth.tryAgain",
  },
  no_access: { title: "auth.noAccess.title", body: "auth.noAccess.body", action: "auth.signOut" },
  service_down: {
    title: "auth.serviceDown.title",
    body: "auth.serviceDown.body",
    action: "auth.tryAgain",
  },
};

/** What a person sees instead of the console: signing in, signed out, or why that did not work. */
export function SignInPage({
  kind,
  onSignIn,
  onSignOut,
}: {
  kind: SignInPageKind;
  onSignIn: () => void;
  onSignOut: () => void;
}) {
  const intl = useIntl();
  const page = kind === "starting" ? undefined : pages[kind];
  return (
    <main className="flex min-h-screen items-center justify-center bg-surface p-6 text-fg">
      {page === undefined ? (
        <p role="status">{intl.formatMessage({ id: "auth.signingIn" })}</p>
      ) : (
        <Card className="max-w-md">
          <div className="flex flex-col items-start gap-3">
            <h1 className="text-xl font-semibold">{intl.formatMessage({ id: page.title })}</h1>
            <p className="text-fg-muted">{intl.formatMessage({ id: page.body })}</p>
            <Button onClick={page.action === "auth.signOut" ? onSignOut : onSignIn}>
              {intl.formatMessage({ id: page.action })}
            </Button>
          </div>
        </Card>
      )}
    </main>
  );
}
