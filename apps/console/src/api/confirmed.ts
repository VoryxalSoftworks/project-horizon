/**
 * A change that names the version it was made from, and what became of it. The service answers `412` for another
 * version, and an answer can be lost, so the thing is read again whatever the answer was.
 */
import { ApiError } from "@horizon/web-kit/lib";

/** Who made it what was asked for: this change, or one before it. */
export type Made = "here" | "before";

export type Outcome<T> =
  /** It is what was asked for. `latest` is it since; without it, it could not be read again. */
  | { kind: "made"; by: Made; latest?: T }
  /** Somebody else changed it first. `isCertain`: this change was refused, and not perhaps made before theirs. */
  | { kind: "conflict"; isCertain: boolean; latest: T }
  | { kind: "refused"; code: string };

export interface Confirmed<T> {
  /** Sends the change, made from the version that was read. */
  send: () => Promise<void>;
  read: () => Promise<T>;
  /** Whether it is what was asked for. */
  isThere: (latest: T) => boolean;
  /** Whether its version is still the one that the change was made from. */
  isUnmoved: (latest: T) => boolean;
}

export async function sendConfirmed<T>({
  send,
  read,
  isThere,
  isUnmoved,
}: Confirmed<T>): Promise<Outcome<T>> {
  let refused: ApiError | undefined;
  try {
    await send();
  } catch (error) {
    refused = error instanceof ApiError ? error : new ApiError("unexpected");
  }
  let latest: T;
  try {
    latest = await read();
  } catch {
    return refused === undefined
      ? { kind: "made", by: "here" }
      : { kind: "refused", code: codeOf(refused) };
  }
  if (refused === undefined) return { kind: "made", by: "here", latest };
  if (isThere(latest)) return { kind: "made", by: "before", latest };
  if (!isUnmoved(latest)) return { kind: "conflict", isCertain: isCertain(refused), latest };
  return { kind: "refused", code: codeOf(refused) }; // one without an answer can still be under way
}

/** Whether the service itself refused, so that nothing was changed. Anything else can have come after the change. */
function isCertain({ problem }: ApiError): boolean {
  const { status } = (problem ?? {}) as { status?: unknown };
  return typeof status === "number" && status >= 400 && status < 500;
}

/** What to say of a change that did not come back as made. */
function codeOf(refused: ApiError): string {
  return isCertain(refused) ? refused.code : "unknown";
}
