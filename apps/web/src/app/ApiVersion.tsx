import { useEffect, useState } from "react";

import { getVersion } from "../api/client";
import { messages } from "./messages";

/** Which API this app is talking to; nothing while it is unknown or unreachable. */
export function ApiVersion() {
  const [version, setVersion] = useState<string>();

  useEffect(() => {
    let mounted = true;
    void getVersion().then((value) => {
      if (mounted) setVersion(value);
    });
    return () => {
      mounted = false;
    };
  }, []);

  if (version === undefined) return null;
  return (
    <p className="px-3 pt-4 text-xs text-fg-muted">
      {messages.apiVersion} {version}
    </p>
  );
}
