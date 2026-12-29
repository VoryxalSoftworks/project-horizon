// @vitest-environment node
import { globSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

import { expect, it } from "vitest";

const src = fileURLToPath(new URL("..", import.meta.url));
const read = (file: string) => readFileSync(`${src}/${file}`, "utf8");

it("has no colour, token or stylesheet of its own: the design system has them all", () => {
  expect(globSync("**/*.css", { cwd: src })).toEqual(["index.css"]);
  expect(read("index.css").trim()).toBe('@import "@horizon/web-kit/styles.css";');
  const screens = globSync("**/*.tsx", { cwd: src });
  expect(screens.length).toBeGreaterThan(5);
  const own = screens.filter((file) =>
    /#[0-9a-f]{3,8}\b|\b(?:rgb|hsl|oklch)a?\(|--hz-|style=/i.test(read(file)),
  );
  expect(own).toEqual([]);
});

it("runs under a policy that allows no inline script or style", () => {
  const page = readFileSync(`${src}/../index.html`, "utf8");
  expect(page).not.toMatch(/<script(?![^>]*\bsrc=)|<style|\bstyle=|\bon\w+=/);
});
