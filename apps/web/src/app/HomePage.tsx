import { messages } from "./messages";

/** The landing page after sign-in. Feature screens link from the navigation as they arrive. */
export function HomePage() {
  return (
    <div className="flex max-w-3xl flex-col gap-3">
      <h1 className="text-2xl font-semibold">{messages.home.title}</h1>
      <p className="text-fg-muted">{messages.home.intro}</p>
    </div>
  );
}
