/** The page of the sign-in's dialog. It opens Keycloak, and gives the pane the answer that comes back. It keeps nothing
 * and exchanges nothing: the pane has what makes the code useful. */
import { loadConfig, type SignInConfig } from "@horizon/web-kit/session";

/** Whether an address is a page of the environment's identity provider: the dialog opens no other. */
export function isOfIssuer(address: string, { issuer }: SignInConfig): boolean {
  if (!URL.canParse(address) || !URL.canParse(issuer)) return false;
  const [to, realm] = [new URL(address), new URL(issuer)];
  return (
    to.origin === realm.origin &&
    to.username === "" &&
    to.password === "" &&
    to.pathname.startsWith(`${realm.pathname.replace(/\/$/, "")}/protocol/openid-connect/`)
  );
}

/** The address to open, made from the issuer's own origin: of what was asked, only its path and query are taken. */
export function issuerAddress(address: string, config: SignInConfig): string | undefined {
  if (!isOfIssuer(address, config)) return undefined;
  const { pathname, search } = new URL(address);
  return `${new URL(config.issuer).origin}${pathname}${search}`;
}

export async function runDialog(
  here: URL,
  open: (url: string) => void = (url) => {
    window.location.replace(url);
  },
  config: () => Promise<SignInConfig> = loadConfig,
): Promise<void> {
  await Office.onReady(); // in the first page too: Office leaves there what the last one needs to know the pane
  const go = async (to: unknown) => {
    const address = typeof to === "string" ? issuerAddress(to, await config()) : undefined;
    if (address !== undefined) open(address);
  };
  const asked = here.searchParams.get("to");
  if (asked !== null) {
    await go(asked);
    return;
  }
  await new Promise<void>((resolve) => {
    Office.context.ui.addHandlerAsync(
      Office.EventType.DialogParentMessageReceived,
      (event: { message: string; origin?: string }) => {
        if (event.origin !== undefined && event.origin !== window.location.origin) return;
        void go((JSON.parse(event.message) as { to?: unknown }).to);
      },
      () => {
        resolve(); // also where Office is too old for it: the pane then opens another dialog
      },
    );
  });
  const answer = new URLSearchParams();
  for (const name of ["code", "state", "iss", "error", "error_description"]) {
    const value = here.searchParams.get(name);
    if (value !== null) answer.set(name, value);
  }
  Office.context.ui.messageParent(JSON.stringify({ search: `?${answer.toString()}` }), {
    targetOrigin: window.location.origin,
  });
}
