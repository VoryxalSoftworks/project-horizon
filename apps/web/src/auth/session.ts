import { Session } from "@horizon/web-kit/session";

/** The app's session, one per tab. */
export const session = new Session();

/** The old address of what `@horizon/web-kit/session` has. Kept so that open branches go on working; new code names the package. */
export {
  CALLBACK_PATH,
  Session,
  SIGNED_OUT_PATH,
  SignInError,
  signInAt,
  type SessionEnd,
  type SessionOptions,
  type SignInFailure,
} from "@horizon/web-kit/session";
