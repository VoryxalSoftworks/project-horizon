import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";
import { Button, Card } from "@horizon/web-kit/design-system";

export interface MadeKeyProps {
  text: string;
  onClose: () => void;
}

/** The new key, this once. Text and not a field, which a browser could fill in again or remember. */
export function MadeKey({ text, onClose }: MadeKeyProps) {
  const intl = useIntl();
  const [copied, setCopied] = useState<"copied" | "notCopied">();
  const card = useRef<HTMLElement>(null);
  const label = useId();
  const warning = useId();
  useLayoutEffect(() => {
    card.current?.focus();
  }, []);
  useEffect(() => {
    // A browser can keep the page as it was, to go back to.
    window.addEventListener("pagehide", onClose);
    return () => {
      window.removeEventListener("pagehide", onClose);
    };
  }, [onClose]);
  return (
    <Card
      ref={card}
      tabIndex={-1}
      aria-describedby={warning}
      title={intl.formatMessage({ id: "admin.apiKeys.made" })}
      className="focus:outline-none"
    >
      <div className="flex flex-col gap-3">
        <p id={warning} className="font-medium">
          {intl.formatMessage({ id: "admin.apiKeys.once" })}
        </p>
        <div>
          <p id={label} className="font-medium">
            {intl.formatMessage({ id: "admin.apiKeys.key" })}
          </p>
          <code aria-labelledby={label} role="group" className="wrap-anywhere select-all">
            {text}
          </code>
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <Button
            onClick={() => {
              setCopied(undefined);
              void copy(text).then((done) => {
                setCopied(done ? "copied" : "notCopied");
              });
            }}
          >
            {intl.formatMessage({ id: "admin.apiKeys.copy" })}
          </Button>
          <Button variant="secondary" onClick={onClose}>
            {intl.formatMessage({ id: "admin.apiKeys.kept" })}
          </Button>
          <p role="status">
            {copied !== undefined && intl.formatMessage({ id: `admin.apiKeys.${copied}` })}
          </p>
        </div>
      </div>
    </Card>
  );
}

/** Whether the clipboard took the text: the browser can refuse, and has none outside https. */
export async function copy(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}
