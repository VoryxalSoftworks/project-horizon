import { existsSync, readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

const app = (path: string) => resolve(import.meta.dirname, "../..", path);
const text = readFileSync(app("public/excel/manifest.xml"), "utf8");
const manifest = new DOMParser().parseFromString(text, "application/xml");
/** What nginx replaces with the environment's address. */
const ORIGIN = "https://horizon.example";

const values = [...manifest.querySelectorAll("*")].flatMap((element) =>
  ["DefaultValue", "Value"].flatMap((name) => element.getAttribute(name) ?? []),
);
const addresses = values.filter((value) => /^\w+:/.test(value));

describe("the manifest of the add-in", () => {
  it("has every address on one https origin, which nginx knows", () => {
    expect(addresses.length).toBeGreaterThan(5);
    expect(new Set(addresses.map((one) => new URL(one).origin))).toEqual(new Set([ORIGIN]));
    expect(readFileSync(app("../../infra/docker/web/nginx.conf"), "utf8")).toContain(
      `sub_filter "${ORIGIN}"`,
    );
  });

  it("names files that exist", () => {
    for (const address of addresses) {
      const { pathname } = new URL(address);
      if (pathname === "/") continue; // the app
      expect([`public${pathname}`, pathname.slice(1)].some((path) => existsSync(app(path)))).toBe(
        true,
      );
    }
  });

  it("asks no more than reading and writing the document", () => {
    const permissions = [...manifest.getElementsByTagName("Permissions")];
    expect(permissions.map((one) => one.textContent)).toEqual(["ReadWriteDocument"]);
  });

  it("defines every text, icon and address that it uses, and no other", () => {
    const ids = [...manifest.querySelectorAll("Resources [id]")].map((one) => one.id);
    const used = [...manifest.querySelectorAll("[resid]")].map((one) => one.getAttribute("resid"));
    expect(new Set(used)).toEqual(new Set(ids));
  });
});
