import { describe, expect, it } from "vitest";

import { partsOf, typedAt, written, wrongWith } from "./mentions";

const ana = { user_id: "u-ana", email: "ana@acme.com" };
const anaBr = { user_id: "u-ana-br", email: "ana@acme.com.br" };
const ze = { user_id: "u-ze", email: "ze+plan@acme.com" };

describe("what is sent", () => {
  it("has a place for each person, in the order of the text", () => {
    expect(written(" @ze+plan@acme.com e @ana@acme.com. @ze+plan@acme.com? ", [ana, ze])).toEqual({
      text: "@[1] e @[2]. @[1]?",
      mentions: ["u-ze", "u-ana"],
    });
  });

  it("tells an address from a longer one, and from one in other words", () => {
    expect(written("@ana@acme.com.br, @ana@acme.com", [ana, anaBr])).toEqual({
      text: "@[1], @[2]",
      mentions: ["u-ana-br", "u-ana"],
    });
    const others = "@ana@acme.community x@ana@acme.com ana@acme.com";
    expect(written(others, [ana])).toEqual({ text: others, mentions: [] });
  });

  it("does not mention who was erased, or was never chosen", () => {
    expect(written("Oi @ana@acme.co", [ana])).toEqual({ text: "Oi @ana@acme.co", mentions: [] });
    expect(written("Oi @ana@acme.com", [])).toEqual({ text: "Oi @ana@acme.com", mentions: [] });
  });

  it("is refused when the API would refuse it, or take it for something else", () => {
    const check = (typed: string, people = [ana]) => wrongWith(typed, written(typed, people));
    expect(check("  ")).toBe("empty");
    expect(check("veja @[1]")).toBe("place");
    expect(check("veja @[1] e @ana@acme.com")).toBe("place");
    expect(check("a[1] @[x] ok")).toBeUndefined();
    expect(check("é".repeat(2000))).toBeUndefined();
    expect(check("é".repeat(2001))).toBe("long");
    // The place counts, not the address; and one character is one, however it is stored.
    expect(check(`@ana@acme.com ${"x".repeat(1995)}`)).toBeUndefined();
    expect(check("😀".repeat(2000))).toBeUndefined();
    const many = Array.from({ length: 11 }, (_, n) => ({
      user_id: `u-${String(n)}`,
      email: `p${String(n)}@acme.com`,
    }));
    expect(check(many.map(({ email }) => `@${email}`).join(" "), many)).toBe("people");
  });
});

describe("the address that is being typed", () => {
  it("starts at an @ that begins a word", () => {
    expect(typedAt("Oi @an", 6)).toEqual({ from: 3, start: "an" });
    expect(typedAt("Oi @ana@ac e mais", 10)).toEqual({ from: 3, start: "ana@ac" });
    expect(typedAt("(@an", 4)).toEqual({ from: 1, start: "an" });
    expect(typedAt("Oi @a", 5)).toBeUndefined();
    expect(typedAt("ana@acme", 8)).toBeUndefined();
    expect(typedAt("Oi @an ", 7)).toBeUndefined();
  });
});

describe("what is read", () => {
  it("has the people in their places", () => {
    const mentions = [{ place: 1, ...ana }];
    expect(partsOf("Oi @[1], e @[2]!", mentions)).toEqual([
      { words: "Oi " },
      { person: mentions[0] },
      { words: ", e " },
      { person: null },
      { words: "!" },
    ]);
  });
});
