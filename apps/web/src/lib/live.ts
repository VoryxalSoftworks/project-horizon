/**
 * What is open on this page, live: the one WebSocket of the tab to `/v1/events` (09-api-design §5).
 *
 * The server sends states, never changes, so nothing has to be put in order or asked for again: after a gap, following a
 * topic again gives its state now. While there is no socket, `connected` is false and each screen does without.
 *
 * The socket lives as long as the token it was given. It gets a newer one only while the person is there: a socket that
 * renewed it alone would keep an idle session from ending. So it ends with an idle person, and comes back with them.
 */
import { session } from "../auth/session";

/** After this long without a sign of the person, the token is not renewed for the socket. */
export const AWAY_MS = 5 * 60_000;
/** The token is renewed this long before the server lets the socket go: the session has a newer one by then. */
export const RENEW_BEFORE_MS = 45_000;
/** The server ends a socket with its token. One that is still here this long after was lost without a word. */
export const LOST_AFTER_MS = 5000;
const FIRST_WAIT_MS = 1000;
const MAX_WAIT_MS = 30_000;
/** A page that goes from one plan to another keeps the socket. */
const LINGER_MS = 2000;
/** How often the others are told where the person is, at most. */
export const SAY_EVERY_MS = 1000;

const SIGNS = ["pointerdown", "pointermove", "wheel", "keydown"] as const;
/** The server will never take what this page says: a version of the app that is too old, or a fault. */
const INVALID = 4400;
const TOO_MANY = 4429;

export interface LivePerson {
  user_id: string;
  /** null for who is no member any more. */
  email: string | null;
  editing: boolean;
  /** The cell they are on, as its topic says it. */
  at: unknown;
}

export interface LiveTopic {
  connected: boolean;
  /** As the server sent it, with `type` and `topic`; undefined until the first one of this connection. */
  state?: Record<string, unknown>;
  /** null: not known. */
  people: LivePerson[] | null;
  /** Of all the others, also those not listed. */
  count: number;
}

export const NOT_LIVE: LiveTopic = { connected: false, people: null, count: 0 };

interface Followed {
  now: LiveTopic;
  listeners: Set<(now: LiveTopic) => void>;
  place: { at: unknown; editing: boolean };
}

export interface LiveOptions {
  url: string;
  /** The token of the signed-in person; undefined with the development identity. */
  token: () => Promise<string | undefined>;
}

export class Live {
  readonly #options: LiveOptions;
  readonly #topics = new Map<string, Followed>();
  #socket: WebSocket | undefined;
  #isReady = false;
  #sent: string | undefined; // the token that the socket has
  #failures = 0;
  #seenAt = Date.now();
  #retry: ReturnType<typeof setTimeout> | undefined;
  #renew: ReturnType<typeof setTimeout> | undefined;
  #lost: ReturnType<typeof setTimeout> | undefined;
  #linger: ReturnType<typeof setTimeout> | undefined;
  #say: ReturnType<typeof setTimeout> | undefined;
  readonly #toSay = new Set<string>();
  #isWatching = false;
  #isOver = false;

  constructor(options: LiveOptions) {
    this.#options = options;
  }

  /** Follows a topic until the function that this gives is called. */
  follow(topic: string, listener: (now: LiveTopic) => void): () => void {
    clearTimeout(this.#linger);
    let followed = this.#topics.get(topic);
    if (followed === undefined) {
      followed = { now: NOT_LIVE, listeners: new Set(), place: { at: null, editing: false } };
      this.#topics.set(topic, followed);
      if (this.#isReady) this.#send({ type: "subscribe", topic });
    }
    followed.listeners.add(listener);
    listener(followed.now);
    this.#watch(true);
    this.#open();
    return () => {
      const mine = this.#topics.get(topic);
      if (mine?.listeners.delete(listener) !== true || mine.listeners.size > 0) return;
      this.#topics.delete(topic);
      this.#toSay.delete(topic);
      if (this.#isReady) this.#send({ type: "unsubscribe", topic });
      if (this.#topics.size === 0)
        this.#linger = setTimeout(() => {
          this.stop();
        }, LINGER_MS);
    };
  }

  /** Where the person is in a topic. The others see the last place, at most once a second. */
  move(topic: string, at: unknown, editing: boolean): void {
    const followed = this.#topics.get(topic);
    if (followed === undefined) return;
    if (JSON.stringify(followed.place) === JSON.stringify({ at, editing })) return;
    followed.place = { at, editing };
    this.#toSay.add(topic);
    if (this.#say !== undefined) return;
    this.#say = setTimeout(() => {
      this.#tellPlaces();
    }, SAY_EVERY_MS);
  }

  #tellPlaces(): void {
    this.#say = undefined;
    if (this.#isReady)
      for (const topic of this.#toSay) {
        const place = this.#topics.get(topic)?.place;
        if (place !== undefined) this.#send({ type: "presence", topic, ...place });
      }
    this.#toSay.clear(); // a socket that opens later says every place
  }

  #open(): void {
    if (this.#socket !== undefined || this.#retry !== undefined || this.#isOver) return;
    if (this.#topics.size === 0 || !this.#isHere()) return;
    const socket = new WebSocket(this.#options.url);
    this.#socket = socket;
    socket.addEventListener("open", () => void this.#authenticate(socket));
    socket.addEventListener("message", (event: MessageEvent<string>) => {
      if (socket === this.#socket) this.#hear(JSON.parse(event.data) as Record<string, unknown>);
    });
    socket.addEventListener("close", (event: CloseEvent) => {
      if (socket === this.#socket) this.#closed(event.code);
    });
  }

  async #authenticate(socket: WebSocket): Promise<void> {
    let token: string | undefined;
    try {
      token = await this.#options.token();
    } catch {
      // The session ended, or its provider is away. The first closes the app; the second passes.
      if (socket === this.#socket && !this.#isReady) socket.close();
      return;
    }
    if (socket !== this.#socket || (this.#isReady && token === this.#sent)) return;
    this.#sent = token;
    this.#send({ type: "authenticate", ...(token === undefined ? {} : { token }) });
  }

  #hear(message: Record<string, unknown>): void {
    if (message.type === "ready") {
      this.#ready(message.ends_in as number | null);
      return;
    }
    const topic = message.topic as string;
    const followed = this.#topics.get(topic);
    if (followed === undefined) return;
    // Not a presence: it can come before the state that then fails.
    if (message.type !== "presence") this.#failures = 0;
    if (message.type === "state") this.#show(followed, { connected: true, state: message });
    if (message.type === "presence")
      this.#show(followed, {
        people: message.people as LivePerson[] | null,
        count: message.count as number,
      });
    if (message.type === "gone" || message.type === "error") this.#show(followed, NOT_LIVE);
  }

  #ready(endsIn: number | null): void {
    clearTimeout(this.#renew);
    clearTimeout(this.#lost);
    if (endsIn !== null) {
      this.#lost = setTimeout(this.#drop, endsIn * 1000 + LOST_AFTER_MS);
      this.#renew = setTimeout(
        () => {
          if (this.#isHere() && this.#socket !== undefined) void this.#authenticate(this.#socket);
        },
        Math.max(1000, endsIn * 1000 - RENEW_BEFORE_MS),
      );
    }
    if (this.#isReady) return;
    this.#isReady = true;
    for (const [topic, { place }] of this.#topics) {
      this.#send({ type: "subscribe", topic });
      if (place.at !== null || place.editing) this.#send({ type: "presence", topic, ...place });
    }
  }

  #closed(code: number): void {
    this.#forget();
    if (code === INVALID) this.#isOver = true;
    this.#failures = code === TOO_MANY ? 10 : this.#failures + 1;
    const wait = Math.min(MAX_WAIT_MS, FIRST_WAIT_MS * 2 ** (this.#failures - 1));
    // Not all at once, after a process that served many has gone.
    this.#retry = setTimeout(
      () => {
        this.#retry = undefined;
        this.#open();
      },
      wait * (0.5 + Math.random() / 2),
    );
  }

  /** Gives up a socket that says nothing, without waiting for the browser to notice. */
  readonly #drop = () => {
    const socket = this.#socket;
    if (socket === undefined) return;
    this.#closed(0);
    socket.close();
  };

  #forget(): void {
    this.#socket = undefined;
    this.#isReady = false;
    this.#sent = undefined;
    clearTimeout(this.#renew);
    clearTimeout(this.#lost);
    for (const followed of this.#topics.values()) this.#show(followed, NOT_LIVE);
  }

  /** Lets the socket go at once. Whoever follows a topic next opens another. */
  stop(): void {
    const socket = this.#socket;
    this.#forget();
    socket?.close();
    clearTimeout(this.#retry);
    this.#retry = undefined;
    this.#failures = 0;
    this.#watch(false);
  }

  #show(followed: Followed, change: Partial<LiveTopic>): void {
    if (change === NOT_LIVE && followed.now === NOT_LIVE) return;
    followed.now = change === NOT_LIVE ? NOT_LIVE : { ...followed.now, ...change };
    for (const listener of followed.listeners) listener(followed.now);
  }

  #send(message: Record<string, unknown>): void {
    if (this.#socket?.readyState === WebSocket.OPEN) this.#socket.send(JSON.stringify(message));
  }

  #isHere(): boolean {
    return Date.now() - this.#seenAt < AWAY_MS;
  }

  readonly #seen = () => {
    if (document.hidden) return;
    const wasAway = !this.#isHere();
    this.#seenAt = Date.now();
    if (!wasAway) return;
    if (this.#socket === undefined) this.#open();
    else void this.#authenticate(this.#socket); // before the socket ends, when there is still time
  };

  #watch(on: boolean): void {
    if (on === this.#isWatching) return;
    this.#isWatching = on;
    if (on) this.#seenAt = Date.now();
    const change = on ? "addEventListener" : "removeEventListener";
    document[change]("visibilitychange", this.#seen);
    window[change]("offline", this.#drop);
    for (const sign of SIGNS) window[change](sign, this.#seen, { passive: true });
  }
}

/** The tab's one socket. */
export const live = new Live({
  url: `${window.location.origin.replace(/^http/, "ws")}/api/v1/events`,
  token: () => session.token(),
});
