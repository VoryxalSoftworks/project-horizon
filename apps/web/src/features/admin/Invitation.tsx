import { useEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";
import { ApiError } from "@horizon/web-kit/lib";
import { Button } from "@horizon/web-kit/design-system";

import { useAccount } from "../../auth/AuthProvider";
import { acceptInvitation } from "./api";
import { errorMessage } from "./messages";
import { pause } from "./pause";

/** The waits before each look for the new roles: about a minute in all. */
export const LOOKS_MS = [1000, 2000, 3000, 5000, 7000, 10_000, 15_000, 17_000];

type State = { kind: "ready" | "working" | "none" | "slow" } | { kind: "failed"; code: string };

/**
 * For a user without a role: accepts their invitation to the organization they are signed in to. Only the API knows
 * whether there is one. The roles are given in the background and come with a new token, so the app renews its own until
 * they are there; then the user has permissions, and this is no longer shown.
 */
export function Invitation() {
  const intl = useIntl();
  const { me, renew } = useAccount();
  const [state, setState] = useState<State>({ kind: "ready" });
  const left = useRef(new AbortController());
  useEffect(() => {
    const controller = new AbortController();
    left.current = controller;
    return () => {
      controller.abort();
    };
  }, []);

  /** Whether the user has roles by now; undefined when that could not be read. */
  async function admitted(): Promise<boolean | undefined> {
    const now = await renew().catch(() => undefined);
    return now && now.permissions.length > 0;
  }

  async function accept() {
    const { signal } = left.current;
    const show = (next: State) => {
      if (!signal.aborted) setState(next);
    };
    show({ kind: "working" });
    try {
      await acceptInvitation();
    } catch (error) {
      const code = error instanceof ApiError ? error.code : "unexpected";
      if (code !== "invitation_not_found") {
        show({ kind: "failed", code });
        return;
      }
      // One accepted before, in another tab or before a slow answer, is not found either.
      const already = await admitted();
      if (already === undefined) show({ kind: "failed", code: "unreachable" });
      else if (!already) show({ kind: "none" });
      return;
    }
    for (const wait of LOOKS_MS) {
      await pause(wait, signal);
      if (signal.aborted || (await admitted())) return;
    }
    show({ kind: "slow" });
  }

  const working = state.kind === "working";
  return (
    <div className="flex flex-col items-start gap-3">
      <p>{intl.formatMessage({ id: "admin.invitation.ask" }, { organization: me.tenant.name })}</p>
      <Button
        aria-disabled={working}
        onClick={() => {
          if (!working) void accept();
        }}
      >
        {intl.formatMessage({ id: "admin.invitation.accept" })}
      </Button>
      {(working || state.kind === "slow") && (
        <p role="status">
          {intl.formatMessage({ id: `admin.invitation.${working ? "working" : "slow"}` })}
        </p>
      )}
      {state.kind === "none" && (
        <p role="alert">{intl.formatMessage({ id: "admin.invitation.none" })}</p>
      )}
      {state.kind === "failed" && (
        <p role="alert">{intl.formatMessage({ id: errorMessage(state.code) })}</p>
      )}
    </div>
  );
}
