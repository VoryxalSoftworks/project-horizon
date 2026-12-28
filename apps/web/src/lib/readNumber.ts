/** The most that the API takes: above it, a number no longer tells one unit from the next. */
const LARGEST = 1e15;

/** The number in a text, as the locale of `sample` writes them; undefined for what is none. `sample`: the parts of
 * 12345.6. A separator in the wrong place is never guessed: "1.5" is no number where the point parts thousands. */
export function readNumber(text: string, sample: Intl.NumberFormatPart[]): number | undefined {
  const mark = (type: string) =>
    `\\${sample.find((part) => part.type === type)?.value ?? (type === "group" ? "," : ".")}`;
  const written = new RegExp(
    `^(\\d+|[1-9]\\d{0,2}(?:${mark("group")}\\d{3})+)(?:${mark("decimal")}(\\d+))?$`,
  );
  const found = written.exec(text.trim());
  if (found === null) return undefined;
  const [, whole = "", decimals = "0"] = found;
  const value = Number(`${whole.replace(/\D/g, "")}.${decimals}`);
  return value <= LARGEST ? value : undefined;
}
