/** A tenant's feature flags: whether each is on, who decided it, and the platform's own decision. It loads by itself, so
 * that the rest of the tenant's page does not wait for it, or fail with it. */
import { type RefObject, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";
import { Button, Card } from "@horizon/web-kit/design-system";
import { ApiError, Failure, useFormat } from "@horizon/web-kit/lib";

import type { Made } from "../../api/confirmed";
import { useConsole } from "../../auth/SignIn";
import { readError } from "../tenants/words";
import { listFlags, type Flag } from "./api";
import { ChangeFlag } from "./ChangeFlag";
import { OnOff } from "./words";

type State =
  { kind: "loading" } | { kind: "failed"; code: string } | { kind: "ready"; flags: Flag[] };

export interface FlagsCardProps {
  tenantId: string;
  /** The tenant's data is being erased, or was: nothing changes any more. */
  isErased: boolean;
}

export function FlagsCard({ tenantId, isErased }: FlagsCardProps) {
  const intl = useIntl();
  const { api } = useConsole();
  const [state, setState] = useState<State>({ kind: "loading" });
  const [round, setRound] = useState(0);
  const [changing, setChanging] = useState<string>();
  const [made, setMade] = useState<Made>();
  const [last, setLast] = useState<string>(); // the flag whose button gets the focus back
  const opener = useRef<HTMLButtonElement>(null);
  const notice = useRef<HTMLParagraphElement>(null);

  useEffect(() => {
    let isCurrent = true;
    listFlags(api, tenantId).then(
      (flags) => {
        if (isCurrent) setState({ kind: "ready", flags });
      },
      (error: unknown) => {
        const code = error instanceof ApiError ? error.code : "unexpected";
        if (isCurrent) setState({ kind: "failed", code });
      },
    );
    return () => {
      isCurrent = false;
    };
  }, [api, tenantId, round]);

  useLayoutEffect(() => {
    if (made !== undefined) notice.current?.focus(); // the form that had the focus is gone
  }, [made]);

  const readAgain = () => {
    setState({ kind: "loading" });
    setRound((before) => before + 1);
  };
  const flags = state.kind === "ready" ? state.flags : [];
  const changed = flags.find(({ key }) => key === changing);
  return (
    <Card title={intl.formatMessage({ id: "flags.title" })}>
      <div className="flex flex-col gap-4">
        {made !== undefined && (
          <p ref={notice} role="status" tabIndex={-1} className="font-medium focus:outline-none">
            {intl.formatMessage({ id: made === "here" ? "flags.done" : "flags.already" })}
          </p>
        )}
        {state.kind === "loading" && (
          <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
        )}
        {state.kind === "failed" && (
          <Failure code={state.code} message={readError} onRetry={readAgain} />
        )}
        {state.kind === "ready" && flags.length === 0 && (
          <p>{intl.formatMessage({ id: "flags.empty" })}</p>
        )}
        {flags.length > 0 && (
          <FlagsTable
            flags={flags}
            canChange={!isErased && changed === undefined}
            last={last}
            opener={opener}
            onChange={(key) => {
              setMade(undefined);
              setChanging(key);
              setLast(key);
            }}
          />
        )}
        {changed !== undefined && (
          <ChangeFlag
            key={changed.key}
            tenantId={tenantId}
            flag={changed}
            onRead={(latest) => {
              setState({ kind: "ready", flags: latest });
            }}
            onMade={(by, latest) => {
              setChanging(undefined);
              setMade(by);
              if (latest === undefined) readAgain();
              else setState({ kind: "ready", flags: latest });
            }}
            onClose={() => {
              setChanging(undefined);
              requestAnimationFrame(() => opener.current?.focus()); // the button is back with the next render
            }}
          />
        )}
      </div>
    </Card>
  );
}

function FlagsTable({
  flags,
  canChange,
  last,
  opener,
  onChange,
}: {
  flags: Flag[];
  canChange: boolean;
  /** The flag that was changed last, and where to put its button. */
  last: string | undefined;
  opener: RefObject<HTMLButtonElement | null>;
  onChange: (key: string) => void;
}) {
  const intl = useIntl();
  const { date } = useFormat();
  const headings = ["flags.flag", "flags.state", "flags.decidedBy", "flags.expires"] as const;
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead className="text-left text-fg-muted">
          <tr>
            {headings.map((id) => (
              <th key={id} scope="col" className="py-2 pr-3">
                {intl.formatMessage({ id })}
              </th>
            ))}
            {canChange && (
              <th scope="col" className="py-2">
                <span className="sr-only">{intl.formatMessage({ id: "flags.action" })}</span>
              </th>
            )}
          </tr>
        </thead>
        <tbody>
          {flags.map(({ key, description, enabled, decided_by, expires }) => (
            <tr key={key} className="border-t border-line-subtle">
              <th scope="row" className="py-2 pr-3 text-left font-medium wrap-anywhere">
                {key}
                <span className="block font-normal text-fg-muted">{description}</span>
              </th>
              <td className="py-2 pr-3">
                <OnOff enabled={enabled} />
              </td>
              <td className="py-2 pr-3">{intl.formatMessage({ id: `flags.by.${decided_by}` })}</td>
              <td className="py-2 pr-3">{date(new Date(`${expires}T12:00:00`))}</td>
              {canChange && (
                <td className="py-2">
                  <Button
                    ref={key === last ? opener : undefined}
                    size="sm"
                    variant="secondary"
                    aria-label={intl.formatMessage({ id: "flags.openFor" }, { flag: key })}
                    onClick={() => {
                      onChange(key);
                    }}
                  >
                    {intl.formatMessage({ id: "flags.open" })}
                  </Button>
                </td>
              )}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
