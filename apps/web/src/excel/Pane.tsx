/** The pane beside the sheet: it signs in, and then reads plans into sheets and sends what was changed in them. */
import { useEffect, useState } from "react";
import { useIntl } from "react-intl";
import { Button, Card, TextField } from "@horizon/web-kit/design-system";
import { SignInError } from "@horizon/web-kit/session";

import { readMe, type Me } from "../auth/me";
import { useLocale } from "../i18n/I18nProvider";
import { isLocale, type MessageId } from "../i18n/locales";
import { ReadPlan } from "./ReadPlan";
import { SheetChanges } from "./SheetChanges";
import type { PaneSession } from "./signIn";

type Now =
  | { kind: "out"; why?: MessageId }
  | { kind: "busy" }
  /** A dialog is open, which the person can lose behind Excel. */
  | { kind: "dialog" }
  | { kind: "in"; me: Me };

const FAILURES: Record<SignInError["reason"], MessageId> = {
  refused: "auth.refused.body",
  unreachable: "auth.unreachable.body",
  expired: "excel.expired",
  not_configured: "auth.notConfigured.body",
};
const NO_ACCOUNT = {
  unauthenticated: "auth.noOrganization.body",
  no_tenant: "auth.organizationNotSetUp.body",
  unreachable: "auth.unreachable.body",
} as const satisfies Record<string, MessageId>;

export function Pane({ pane }: { pane: PaneSession }) {
  const intl = useIntl();
  const { setLocale } = useLocale();
  const [now, setNow] = useState<Now>({ kind: "out" });
  /** Goes up when a sheet was made, so that it is looked at. */
  const [sheets, setSheets] = useState(0);
  const [sending, setSending] = useState(false);

  useEffect(
    () =>
      pane.session.onEnd((end) => {
        setNow({ kind: "out", why: end === "expired" ? "excel.expired" : undefined });
      }),
    [pane],
  );

  const signIn = async (company: string) => {
    setNow({ kind: "dialog" });
    try {
      await pane.signIn(company === "" ? undefined : company);
      setNow({ kind: "busy" });
      const answer = await readMe(pane.session);
      if (answer.kind !== "me") {
        setNow({ kind: "out", why: NO_ACCOUNT[answer.kind] });
        return;
      }
      const { locale } = answer.me;
      if (locale !== null && isLocale(locale)) setLocale(locale);
      setNow({ kind: "in", me: answer.me });
    } catch (error) {
      setNow({
        kind: "out",
        why: FAILURES[error instanceof SignInError ? error.reason : "refused"],
      });
    }
  };

  return (
    <main className="flex min-h-screen flex-col gap-4 bg-bg p-3 text-sm text-fg">
      <h1 className="text-lg font-semibold">{intl.formatMessage({ id: "excel.title" })}</h1>
      {now.kind === "in" ? (
        <>
          <header className="flex flex-wrap items-center justify-between gap-2">
            <p>
              {intl.formatMessage(
                { id: "excel.signedInAs" },
                { name: now.me.display_name ?? "", tenant: now.me.tenant.name },
              )}
            </p>
            <Button
              size="sm"
              variant="ghost"
              onClick={() => {
                pane.signOut().catch(() => {
                  setNow({ kind: "out", why: "excel.signedOutHere" });
                });
              }}
            >
              {intl.formatMessage({ id: "auth.signOut" })}
            </Button>
          </header>
          <SheetChanges key={sheets} me={now.me} onSending={setSending} />
          <ReadPlan
            disabled={sending}
            onWritten={() => {
              setSheets((before) => before + 1);
            }}
          />
        </>
      ) : (
        <SignIn now={now} onSignIn={(company) => void signIn(company)} />
      )}
    </main>
  );
}

function SignIn({
  now,
  onSignIn,
}: {
  now: Exclude<Now, { kind: "in" }>;
  onSignIn: (company: string) => void;
}) {
  const intl = useIntl();
  const [company, setCompany] = useState("");
  return (
    <Card>
      <form
        className="flex flex-col gap-3"
        onSubmit={(event) => {
          event.preventDefault();
          onSignIn(company.trim());
        }}
      >
        {now.kind === "out" && now.why !== undefined && (
          <p role="alert">{intl.formatMessage({ id: now.why })}</p>
        )}
        {now.kind === "dialog" && (
          <p role="status">{intl.formatMessage({ id: "excel.signIn.dialog" })}</p>
        )}
        {now.kind === "busy" && <p role="status">{intl.formatMessage({ id: "auth.signingIn" })}</p>}
        <TextField
          label={intl.formatMessage({ id: "excel.signIn.company" })}
          hint={intl.formatMessage({ id: "excel.signIn.companyHint" })}
          value={company}
          autoComplete="organization"
          spellCheck={false}
          onChange={(event) => {
            setCompany(event.target.value);
          }}
        />
        <Button type="submit" disabled={now.kind === "busy"}>
          {intl.formatMessage({ id: "auth.signIn" })}
        </Button>
      </form>
    </Card>
  );
}
