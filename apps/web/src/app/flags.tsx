/**
 * Feature flags of the signed-in tenant, read at boot, and again when the user's permissions change, from `GET /v1/feature-flags` (10-frontend §6).
 *
 * `useFlag(key)` says whether a feature is on. A flag is off until the flags load, when they can't be read and
 * when the API does not know it: a dark feature stays hidden whatever goes wrong. The web app only hides what is
 * off; the API enforces every flag on its own.
 */
import { createContext, useContext, useEffect, useState, type ReactNode } from "react";

import { getFeatureFlags } from "../api/client";

type Flags = ReadonlyMap<string, boolean>;

const NONE: Flags = new Map();
const FlagsContext = createContext<Flags>(NONE);

export interface FlagsProviderProps {
  children: ReactNode;
  /** What the reader may do: a change of it reads the flags again, which a user without a role can't read. */
  readAs?: string;
}

/** Reads the flags and gives them to every screen below it. */
export function FlagsProvider({ children, readAs }: FlagsProviderProps) {
  const [flags, setFlags] = useState<Flags>(NONE);

  useEffect(() => {
    let mounted = true;
    void getFeatureFlags().then((loaded) => {
      if (mounted) setFlags(loaded);
    });
    return () => {
      mounted = false;
    };
  }, [readAs]);

  return <FlagsContext.Provider value={flags}>{children}</FlagsContext.Provider>;
}

/** Whether the feature behind `key` (`<module>.<name>`) is on for the tenant. */
export function useFlag(key: string): boolean {
  return useContext(FlagsContext).get(key) ?? false;
}
