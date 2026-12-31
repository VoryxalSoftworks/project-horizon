/**
 * The platform's decision on one flag for one tenant. It shows what the tenant has now and what it will have, and sends
 * only when that is confirmed, naming the version it was made from. When somebody else decided meanwhile, it shows that
 * and keeps what was picked.
 */
import { useLayoutEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";
import { SelectField } from "@horizon/web-kit/design-system";
import { ActionForm } from "@horizon/web-kit/lib";

import { sendConfirmed, type Made } from "../../api/confirmed";
import { useConsole } from "../../auth/SignIn";
import { decideFlag, flagIn, listFlags, type Flag, type PlatformDecision } from "./api";
import { flagError, heldAfter, OnOff } from "./words";

const DECISIONS = { on: true, off: false, none: null } as const;
type Picked = keyof typeof DECISIONS;
const PICKS = Object.keys(DECISIONS) as Picked[];

function pickedOf(decision: PlatformDecision): Picked {
  if (decision === null) return "none";
  return decision ? "on" : "off";
}

type Stopped = { kind: "error"; code: string } | { kind: "conflict"; isCertain: boolean };

export interface ChangeFlagProps {
  tenantId: string;
  /** The flag as it is now, as far as this page knows. */
  flag: Flag;
  /** The flags were read again. */
  onRead: (latest: Flag[]) => void;
  /** The decision is what was asked for. `latest` are the flags since; without it, they could not be read again. */
  onMade: (by: Made, latest?: Flag[]) => void;
  onClose: () => void;
}

export function ChangeFlag({ tenantId, flag, onRead, onMade, onClose }: ChangeFlagProps) {
  const intl = useIntl();
  const { api } = useConsole();
  const [opened] = useState(flag);
  const [picked, setPicked] = useState(() => pickedOf(flag.platform));
  const [isUnchanged, setUnchanged] = useState(false);
  const [stopped, setStopped] = useState<Stopped>();
  const alert = useRef<HTMLParagraphElement>(null);
  const conflict = stopped?.kind === "conflict" ? stopped : undefined;
  useLayoutEffect(() => {
    if (conflict !== undefined) alert.current?.focus();
  }, [conflict]);

  const { key, version } = flag;
  const wanted = DECISIONS[picked];
  const send = async () => {
    setStopped(undefined);
    setUnchanged(wanted === flag.platform);
    if (wanted === flag.platform) return;
    const outcome = await sendConfirmed({
      send: () => decideFlag(api, tenantId, flag, wanted),
      read: async () => {
        const flags = await listFlags(api, tenantId);
        flagIn(flags, key);
        return flags;
      },
      isThere: (flags) => flagIn(flags, key).platform === wanted,
      isUnmoved: (flags) => flagIn(flags, key).version === version,
    });
    if (outcome.kind === "made") {
      onMade(outcome.by, outcome.latest);
    } else if (outcome.kind === "conflict") {
      onRead(outcome.latest);
      setStopped({ kind: "conflict", isCertain: outcome.isCertain });
    } else {
      setStopped({ kind: "error", code: outcome.code });
    }
  };

  const columns = [
    ...(conflict === undefined ? [] : [{ id: "change.seen", held: opened } as const]),
    { id: "change.before", held: flag } as const,
    { id: "change.after", held: heldAfter(flag, wanted) } as const,
  ];
  const label = intl.formatMessage({ id: "flags.changeTitle" }, { flag: key });
  return (
    <div className="border-t border-line-subtle pt-4">
      <ActionForm
        label={label}
        action={intl.formatMessage({ id: "change.confirm" })}
        code={stopped?.kind === "error" ? stopped.code : undefined}
        message={flagError}
        onSubmit={send}
        onClose={onClose}
      >
        <h3 className="text-base font-semibold wrap-anywhere">{label}</h3>
        {conflict !== undefined && (
          <p
            ref={alert}
            role="alert"
            tabIndex={-1}
            className="font-medium text-danger focus:outline-none"
          >
            {intl.formatMessage({
              id: conflict.isCertain ? "flags.conflict" : "flags.conflictUnknown",
            })}
          </p>
        )}
        <SelectField
          label={intl.formatMessage({ id: "flags.decision" })}
          value={picked}
          onChange={(value) => {
            setPicked(value as Picked);
            setUnchanged(false);
          }}
        >
          {PICKS.map((pick) => (
            <option key={pick} value={pick}>
              {intl.formatMessage({ id: `flags.pick.${pick}` })}
            </option>
          ))}
        </SelectField>
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <caption className="sr-only">{label}</caption>
            <thead className="text-left text-fg-muted">
              <tr>
                <th scope="col" className="py-2 pr-3">
                  {intl.formatMessage({ id: "change.what" })}
                </th>
                {columns.map(({ id }) => (
                  <th key={id} scope="col" className="py-2 pr-3">
                    {intl.formatMessage({ id })}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              <tr className="border-t border-line-subtle">
                <th scope="row" className="py-2 pr-3 text-left font-medium">
                  {intl.formatMessage({ id: "flags.state" })}
                </th>
                {columns.map(({ id, held }) => (
                  <td key={id} className="py-2 pr-3">
                    <OnOff enabled={held.enabled} />
                  </td>
                ))}
              </tr>
              <tr className="border-t border-line-subtle">
                <th scope="row" className="py-2 pr-3 text-left font-medium">
                  {intl.formatMessage({ id: "flags.decidedBy" })}
                </th>
                {columns.map(({ id, held }) => (
                  <td key={id} className="py-2 pr-3">
                    {intl.formatMessage({ id: `flags.by.${held.decided_by}` })}
                  </td>
                ))}
              </tr>
            </tbody>
          </table>
        </div>
        {isUnchanged && (
          <p role="alert" className="font-medium">
            {intl.formatMessage({ id: "flags.noChange" })}
          </p>
        )}
        <p className="text-fg-muted">
          {intl.formatMessage({ id: "flags.follow" })}{" "}
          {intl.formatMessage({ id: "change.audited" })}
        </p>
      </ActionForm>
    </div>
  );
}
