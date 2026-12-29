import { render, screen } from "@testing-library/react";
import { FormattedMessage } from "react-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useFormat } from "@horizon/web-kit/lib";

import { I18nProvider } from "./I18nProvider";
import { LOCALE_STORAGE_KEY, catalogues } from "./locales";

function Sample() {
  const format = useFormat();
  return (
    <p>
      <FormattedMessage id="home.title" /> {format.number(1234.56)}
    </p>
  );
}

describe("I18nProvider", () => {
  afterEach(() => {
    localStorage.clear();
    vi.restoreAllMocks();
  });

  it("in es-419, shows es-419 messages with the browser country's number format", () => {
    vi.spyOn(navigator, "languages", "get").mockReturnValue(["es-AR"]);
    localStorage.setItem(LOCALE_STORAGE_KEY, "es-419");
    render(
      <I18nProvider>
        <Sample />
      </I18nProvider>,
    );
    expect(screen.getByText(`${catalogues["es-419"]["home.title"]} 1.234,56`)).toBeInTheDocument();
    expect(document.documentElement.lang).toBe("es-419");
  });
});
