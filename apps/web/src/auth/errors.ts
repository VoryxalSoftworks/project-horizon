/**
 * Why nobody could be signed in:
 * - `not_configured`: the environment names no usable identity provider;
 * - `unreachable`: Keycloak or the app's server did not answer; trying again may work;
 * - `refused`: Keycloak, or a check of its answer, said no;
 * - `expired`: the session is over.
 */
export type SignInFailure = "not_configured" | "unreachable" | "refused" | "expired";

export class SignInError extends Error {
  constructor(
    readonly reason: SignInFailure,
    options?: ErrorOptions,
  ) {
    super(reason, options);
    this.name = "SignInError";
  }
}
