import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { applyTheme, storedThemeChoice } from "@horizon/web-kit/lib";

import "../index.css";
import { callAs } from "../api/client";
import { I18nProvider } from "../i18n/I18nProvider";
import { Pane } from "./Pane";
import { paneSession } from "./signIn";

const root = document.getElementById("root");
if (root === null) throw new Error("excel/index.html has no #root element");
applyTheme(storedThemeChoice());

const pane = paneSession();
callAs(pane.session);

void Office.onReady().then(() => {
  createRoot(root).render(
    <StrictMode>
      <I18nProvider>
        <Pane pane={pane} />
      </I18nProvider>
    </StrictMode>,
  );
});
