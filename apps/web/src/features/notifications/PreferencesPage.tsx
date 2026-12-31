import { Link } from "@tanstack/react-router";
import { useId, useState, type SubmitEvent } from "react";
import { useIntl } from "react-intl";
import { ApiError, Failure, useLoad } from "@horizon/web-kit/lib";
import { Button, cx, focusRing } from "@horizon/web-kit/design-system";

import { readPreferences, savePreferences, type Preference } from "./api";
import { errorMessage, kindName } from "./messages";

const CHANNELS = [
  ["in_app", "notifications.preferences.inApp"],
  ["mail", "notifications.preferences.mail"],
] as const;

/** The kinds of the company's sign-in and its directory. */
const OF_SSO: readonly Preference["kind"][] = ["sso_ending", "scim_key_ending"];

export interface PreferencesPageProps {
  /** Whether the user is told of the company's sign-in: only who manages it is. */
  managesSso: boolean;
  /** Whether the user is told of purchases: only who decides on them is. */
  managesPurchases: boolean;
}

/** Where the user wants each kind of notification: in the app, by mail, both or neither. */
export function PreferencesPage({ managesSso, managesPurchases }: PreferencesPageProps) {
  const intl = useIntl();
  const [attempt, setAttempt] = useState(0);
  const loaded = useLoad(readPreferences, String(attempt));
  return (
    <div className="flex max-w-3xl flex-col gap-4">
      <h1 className="text-2xl font-semibold">
        {intl.formatMessage({ id: "notifications.preferences.title" })}
      </h1>
      <p>{intl.formatMessage({ id: "notifications.preferences.about" })}</p>
      {loaded.kind === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {loaded.kind === "failed" && (
        <Failure
          code={loaded.code}
          message={errorMessage}
          onRetry={() => {
            setAttempt((before) => before + 1);
          }}
        />
      )}
      {loaded.kind === "ready" && (
        <PreferencesForm
          initial={loaded.value.filter(
            ({ kind }) =>
              (managesSso || !OF_SSO.includes(kind)) &&
              (managesPurchases || kind !== "urgent_purchases"),
          )}
        />
      )}
      <Link to="/notifications" className="self-start text-accent underline">
        {intl.formatMessage({ id: "notifications.title" })}
      </Link>
    </div>
  );
}

function PreferencesForm({ initial }: { initial: Preference[] }) {
  const intl = useIntl();
  const id = useId();
  const [chosen, setChosen] = useState(initial);
  const [saved, setSaved] = useState<Preference[]>(); // the choices the API last took
  const [sending, setSending] = useState(false);
  const [code, setCode] = useState<string>();

  const save = async () => {
    setSending(true);
    setCode(undefined);
    setSaved(undefined); // so that a second save is announced too
    try {
      await savePreferences(chosen);
      setSaved(chosen);
    } catch (error) {
      setCode(error instanceof ApiError ? error.code : "unexpected");
    } finally {
      setSending(false);
    }
  };

  return (
    <form
      className="flex flex-col gap-4"
      onSubmit={(event: SubmitEvent) => {
        event.preventDefault();
        if (!sending) void save();
      }}
    >
      {chosen.map((one) => (
        <fieldset key={one.kind} className="flex flex-col gap-2">
          <legend className="mb-2 text-sm font-medium">{kindName(intl, one.kind)}</legend>
          {CHANNELS.map(([channel, label]) => (
            <div key={channel} className="flex items-center gap-2">
              <input
                id={`${id}-${one.kind}-${channel}`}
                type="checkbox"
                className={cx("accent-accent", focusRing)}
                checked={one[channel]}
                onChange={(event) => {
                  const { checked } = event.target;
                  setChosen((before) =>
                    before.map((other) =>
                      other.kind === one.kind ? { ...other, [channel]: checked } : other,
                    ),
                  );
                }}
              />
              <label htmlFor={`${id}-${one.kind}-${channel}`} className="text-sm">
                {intl.formatMessage({ id: label })}
              </label>
            </div>
          ))}
        </fieldset>
      ))}
      {code !== undefined && (
        <p role="alert" className="text-sm font-medium text-danger">
          {intl.formatMessage({ id: errorMessage(code) })}
        </p>
      )}
      <div className="flex flex-wrap items-center gap-3">
        <Button type="submit" aria-disabled={sending}>
          {intl.formatMessage({ id: "notifications.preferences.save" })}
        </Button>
        <p role="status" className="text-sm">
          {saved === chosen && intl.formatMessage({ id: "notifications.preferences.saved" })}
        </p>
      </div>
    </form>
  );
}
