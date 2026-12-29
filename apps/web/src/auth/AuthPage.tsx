import { useIntl } from "react-intl";
import type { SessionEnd, SignInFailure } from "@horizon/web-kit/session";
import { Button, Card } from "@horizon/web-kit/design-system";

import type { MessageId } from "../i18n/locales";

export type AuthPageKind =
  "starting" | SignInFailure | SessionEnd | "no_organization" | "organization_not_set_up";

interface Page {
  title: MessageId;
  body: MessageId;
  action: "sign-in" | "try-again" | "sign-out";
}

const pages: Record<Exclude<AuthPageKind, "starting">, Page> = {
  "signed-out": {
    title: "auth.signedOut.title",
    body: "auth.signedOut.body",
    action: "sign-in",
  },
  expired: { title: "auth.expired.title", body: "auth.expired.body", action: "sign-in" },
  refused: { title: "auth.refused.title", body: "auth.refused.body", action: "try-again" },
  unreachable: {
    title: "auth.unreachable.title",
    body: "auth.unreachable.body",
    action: "try-again",
  },
  not_configured: {
    title: "auth.notConfigured.title",
    body: "auth.notConfigured.body",
    action: "try-again",
  },
  no_organization: {
    title: "auth.noOrganization.title",
    body: "auth.noOrganization.body",
    action: "sign-out",
  },
  organization_not_set_up: {
    title: "auth.organizationNotSetUp.title",
    body: "auth.organizationNotSetUp.body",
    action: "sign-out",
  },
};

const labels: Record<Page["action"], MessageId> = {
  "sign-in": "auth.signIn",
  "try-again": "auth.tryAgain",
  "sign-out": "auth.signOut",
};

/** What a user sees instead of the app: signing in, signed out, or why that did not work. */
export function AuthPage({
  kind,
  onSignIn,
  onSignOut,
}: {
  kind: AuthPageKind;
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
            <Button onClick={page.action === "sign-out" ? onSignOut : onSignIn}>
              {intl.formatMessage({ id: labels[page.action] })}
            </Button>
          </div>
        </Card>
      )}
    </main>
  );
}
